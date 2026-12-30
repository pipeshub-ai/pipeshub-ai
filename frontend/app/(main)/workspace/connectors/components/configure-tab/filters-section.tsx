'use client';

import React, { useCallback, useContext, useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  Flex,
  Text,
  Select,
  Button,
  Box,
  Badge,
  DropdownMenu,
  Switch,
  IconButton,
  Checkbox,
  Popover,
  TextField,
} from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Spinner } from '@/app/components/ui/spinner';
import { HelpTooltip } from '@/app/components/ui/help-tooltip';
import { FormField } from '@/app/(main)/workspace/components/form-field';
import { FilterDropdown } from '@/app/components/ui/filter-dropdown';
import { DateRangePicker } from '@/app/components/ui/date-range-picker';
import type { DateFilterType } from '@/app/components/ui/date-range-picker';
import { TagInput } from '@/app/(main)/workspace/components/tag-input';
import type { TagItem } from '@/app/(main)/workspace/components/tag-input';
import { useConnectorsStore } from '../../store';
import { ConnectorsApi } from '../../api';
import type { FilterSchemaField } from '../../types';
import { isMeaningfulFilterRow } from '../../utils/sync-filter-save-guards';
import { withServerReason } from '../../utils/failure-messages';
import {
  FOLDER_PATH_PROBLEM_KEYS,
  folderPathProblems,
  looksLikeAFileType,
} from '../../utils/folder-path-rules';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { WorkspaceRightPanelBodyPortalContext } from '@/app/(main)/workspace/components/workspace-right-panel';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';

type FilterSection = 'sync' | 'indexing';

/** Legacy parity: shown in its own card above sync/indexing filter accordions (not in “Indexing filters”). */
const MANUAL_INDEXING_FIELD_NAME = 'enable_manual_sync';

const INITIAL_LIMIT = 20;
const PAGE_LIMIT = 20;
const MAX_OPTIONS_IN_MEMORY = 5000;
/** Empty pages followed in a row before giving up on a load (each is one bounded request). */
const EMPTY_PAGE_HOPS = 50;
/** Saved values one label lookup sends (the connector service refuses more). */
const MAX_LABEL_LOOKUP = 100;

const inputLike: React.CSSProperties = {
  height: 32,
  width: '100%',
  padding: '6px 8px',
  borderRadius: 'var(--radius-2)',
  border: '1px solid var(--gray-a5)',
  fontSize: 14,
  boxSizing: 'border-box',
  backgroundColor: 'var(--color-surface)',
};

/** `datetime-local` expects `YYYY-MM-DDTHH:mm` in local time (legacy time-utils + MUI parity). */
function epochMsToDatetimeLocal(ms: number): string {
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return '';
  const y = d.getFullYear();
  const mo = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  const h = String(d.getHours()).padStart(2, '0');
  const min = String(d.getMinutes()).padStart(2, '0');
  return `${y}-${mo}-${day}T${h}:${min}`;
}

function datetimeLocalToEpochMs(s: string): number | null {
  const t = new Date(s).getTime();
  if (!s?.trim() || Number.isNaN(t)) return null;
  return t;
}

function pieceToDatetimeLocal(v: unknown): string {
  if (v === null || v === undefined || v === '') return '';
  if (typeof v === 'number') {
    return v > 0 ? epochMsToDatetimeLocal(v) : '';
  }
  if (typeof v === 'string') {
    const trimmed = v.trim();
    if (!trimmed) return '';
    const asNum = Number(trimmed);
    if (!Number.isNaN(asNum) && asNum > 0 && String(asNum) === trimmed) {
      return epochMsToDatetimeLocal(asNum);
    }
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(trimmed)) {
      return trimmed.slice(0, 16);
    }
    const t = new Date(trimmed).getTime();
    return !Number.isNaN(t) && t > 0 ? epochMsToDatetimeLocal(t) : '';
  }
  return '';
}

/** Map saved filter value (epoch in `start`/`end`, etc.) to strings for `<input type="datetime-local">`. */
function datetimeFilterDisplayPair(operator: string, rawValue: unknown): { start: string; end: string } {
  const op = operator.toLowerCase();
  if (op.startsWith('last_')) {
    return { start: '', end: '' };
  }

  if (
    rawValue &&
    typeof rawValue === 'object' &&
    !Array.isArray(rawValue) &&
    'start' in rawValue &&
    'end' in rawValue
  ) {
    const r = rawValue as { start?: unknown; end?: unknown };
    return {
      start: pieceToDatetimeLocal(r.start),
      end: pieceToDatetimeLocal(r.end),
    };
  }

  if (typeof rawValue === 'number' && rawValue > 0) {
    const local = epochMsToDatetimeLocal(rawValue);
    if (op === 'is_before') return { start: '', end: local };
    if (op === 'is_after') return { start: local, end: '' };
    return { start: local, end: '' };
  }

  if (typeof rawValue === 'string' && rawValue.trim()) {
    const n = Number(rawValue.trim());
    if (!Number.isNaN(n) && n > 0 && String(n) === rawValue.trim()) {
      const local = epochMsToDatetimeLocal(n);
      if (op === 'is_before') return { start: '', end: local };
      if (op === 'is_after') return { start: local, end: '' };
      return { start: local, end: '' };
    }
  }

  return { start: '', end: '' };
}

/** Persist editor state in the same shape the connector API expects (epoch ms or null). */
function persistDatetimeRangeValue(
  operator: string,
  startLocal: string,
  endLocal: string
): { start: number | null; end: number | null } {
  const op = operator.toLowerCase();
  if (op.startsWith('last_')) {
    return { start: null, end: null };
  }
  const s = datetimeLocalToEpochMs(startLocal);
  const e = datetimeLocalToEpochMs(endLocal);
  if (op === 'is_after') {
    return { start: s, end: null };
  }
  if (op === 'is_before') {
    return { start: null, end: e };
  }
  return { start: s, end: e };
}

/** Re-map stored value when the user picks a different datetime operator (legacy parity). */
function coerceDatetimePersistedForOperator(operator: string, rawValue: unknown) {
  const { start, end } = datetimeFilterDisplayPair(operator, rawValue);
  return persistDatetimeRangeValue(operator, start, end);
}

function formatOperatorLabel(operator: string, t: TFunction): string {
  const defaultValue = operator
    .split('_')
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1).toLowerCase())
    .join(' ');
  return t(`workspace.connectors.filters.operators.${operator.toLowerCase()}`, { defaultValue });
}

/** Align connector datetime operators with shared `DateRangePicker` modes (users / workspace filters). */
function operatorToDateFilterType(operator: string): DateFilterType {
  const o = operator.toLowerCase();
  if (o === 'is_after') return 'after';
  if (o === 'is_before') return 'before';
  if (o === 'is_between') return 'between';
  if (o === 'on' || o === 'equals' || o === 'is') return 'on';
  return 'between';
}

interface FilterRowValue {
  operator: string;
  value: unknown;
  type?: string;
}

function isFilterRowValue(v: unknown): v is FilterRowValue {
  return (
    typeof v === 'object' &&
    v !== null &&
    'operator' in v &&
    typeof (v as FilterRowValue).operator === 'string'
  );
}

function booleanDefaultValue(field: FilterSchemaField): boolean {
  if (typeof field.defaultValue === 'boolean') return field.defaultValue;
  /** Schema omission must not imply ON — matches manual-indexing copy (OFF is default). */
  return false;
}

function defaultFilterOperator(field: FilterSchemaField): string {
  if (field.noImplicitOperatorDefault) {
    const d = field.defaultOperator?.trim();
    if (d) return d;
    return '';
  }
  const fromSchema = field.defaultOperator ?? field.operators?.[0] ?? 'is';
  return String(fromSchema).trim() || 'is';
}

function getRow(field: FilterSchemaField, raw: unknown): FilterRowValue {
  if (isFilterRowValue(raw)) {
    const op = raw.operator?.trim()
      ? raw.operator
      : defaultFilterOperator(field);
    return {
      operator: op,
      value: raw.value,
      type: raw.type || field.filterType,
    };
  }
  // For datetime fields, honour an explicit defaultValue from the schema before
  // falling back to the null-valued default. This lets the backend pre-populate
  // a specific date range (e.g. { operator: 'is_after', value: { start: epoch } }).
  if (field.filterType === 'datetime' && isFilterRowValue(field.defaultValue)) {
    const dv = field.defaultValue as FilterRowValue;
    return {
      operator: dv.operator?.trim() || defaultFilterOperator(field),
      value: dv.value,
      type: field.filterType,
    };
  }
  return {
    operator: defaultFilterOperator(field),
    value:
      field.filterType === 'list' || field.filterType === 'select'
        ? []
        : field.filterType === 'boolean'
          ? booleanDefaultValue(field)
          : field.filterType === 'datetime'
            ? { start: null, end: null }
            : '',
    type: field.filterType,
  };
}

/** Indexing filters: legacy UI kept any row with an operator visible (incl. empty lists / default booleans). */
function hasActiveFilterRow(raw: unknown): boolean {
  if (raw === undefined || raw === null) return false;
  if (!isFilterRowValue(raw)) return false;
  return Boolean(String(raw.operator || '').trim());
}

function summarizeCommittedFilter(
  field: FilterSchemaField,
  row: FilterRowValue,
  section: FilterSection,
  t: TFunction,
  lookedUp: Record<string, string> = {}
): string {
  const op = formatOperatorLabel(row.operator, t);
  const ft = String(field.filterType ?? '').toLowerCase();
  if (ft === 'select') {
    const id = listFilterIds(row.value)[0];
    return id ? (lookedUp[id] ?? listFilterLabelsById(row.value)[id] ?? id) : '';
  }
  if (ft === 'list' || ft === 'multiselect' || isListLikeField(field)) {
    const ids = listFilterIds(row.value);
    if (ids.length === 0) return op;
    const byId = { ...listFilterLabelsById(row.value), ...lookedUp };
    const parts = ids.map((id) => byId[id] || id);
    const joined = parts.join(', ');
    const max = 80;
    const tail = joined.length <= max ? joined : `${joined.slice(0, max - 1)}…`;
    return `${op} · ${tail}`;
  }
  if (ft === 'datetime') {
    const opLower = row.operator.toLowerCase();
    if (opLower.startsWith('last_')) return `${op}`;
    const { start: ds, end: de } = datetimeFilterDisplayPair(row.operator, row.value);
    return ds || de ? `${op} · ${t('workspace.connectors.filters.dateRange')}` : op;
  }
  if (ft === 'boolean') {
    const yn = row.value ? t('common.yes') : t('common.no');
    if (section === 'indexing') return yn;
    return `${op} · ${yn}`;
  }
  const s = row.value === undefined || row.value === null ? '' : String(row.value);
  const short = s.length > 36 ? `${s.slice(0, 34)}…` : s;
  return short ? `${op} · ${short}` : op;
}

function isSelectField(field: FilterSchemaField): boolean {
  const ft = String(field.filterType ?? '').toLowerCase();
  return ft === 'select';
}

function isListLikeField(field: FilterSchemaField): boolean {
  if (field.fieldType === 'MULTISELECT' || field.fieldType === 'TAGS') return true;
  const ft = String(field.filterType ?? '').toLowerCase();
  return ft === 'list' || ft === 'multiselect';
}

/**
 * LIST filters with option_source_type=MANUAL have no predefined/dynamic options for the
 * user to pick from — the value IS whatever the user types (e.g. arbitrary folder/drive IDs).
 * These get a free-text tag input instead of the dropdown used by static/dynamic list filters.
 */
function isFreeTextListField(field: FilterSchemaField): boolean {
  const ft = String(field.filterType ?? '').toLowerCase();
  return ft === 'list' && field.optionSourceType === 'manual';
}

/** API may return list values as string[] or { id, label }[] (Confluence / legacy). */
function listFilterIds(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const out: string[] = [];
  for (const item of raw) {
    if (typeof item === 'string' && item.trim()) out.push(item);
    else if (item && typeof item === 'object' && 'id' in item) {
      const id = (item as { id?: unknown }).id;
      if (typeof id === 'string' && id) out.push(id);
    }
  }
  return out;
}

function listFilterLabelsById(raw: unknown): Record<string, string> {
  const map: Record<string, string> = {};
  if (!Array.isArray(raw)) return map;
  for (const item of raw) {
    if (typeof item === 'string' && item) {
      map[item] = item;
    } else if (item && typeof item === 'object' && 'id' in item) {
      const id = String((item as { id?: unknown }).id ?? '');
      if (!id) continue;
      const label = (item as { label?: unknown }).label;
      map[id] = typeof label === 'string' && label.trim() ? label : id;
    }
  }
  return map;
}

/**
 * Pickers that narrow to a parent the user already picked, keyed by the child
 * filter name -> the candidate parent filters; the first one the connector has wins.
 */
const OPTION_SCOPE_PARENT_FIELDS: Record<string, string[]> = {
  project_ids: ['group_ids'], // GitLab: projects under the selected groups
  repo_ids: ['org_ids'], // GitHub: repos under the selected orgs
  branch: ['repo_ids', 'project_ids'], // GitHub / GitLab: branches of the selected repository
  folder_ids: ['site_ids'], // SharePoint: folders of the selected sites, saved or not
};

/** Sync filters that only make sense for one parent selection, cleared when it changes. */
const CLEARED_ON_PARENT_CHANGE: Record<string, string[]> = {
  repo_ids: ['branch'],
  project_ids: ['branch'],
};

function optionsScopeParent(
  childFieldName: string,
  syncValues: Record<string, unknown> | undefined
): string | undefined {
  const parents = OPTION_SCOPE_PARENT_FIELDS[childFieldName];
  if (!parents || !syncValues) return undefined;
  return parents.find((p) => syncValues[p] !== undefined && syncValues[p] !== null);
}

function rowIds(raw: unknown): string[] {
  return isFilterRowValue(raw) ? listFilterIds(raw.value) : [];
}

/** More than this many parents do not fit in a request's address: the picker then goes by the saved ones. */
const MAX_SCOPE_SITES = 20;

/** Scope a repository picker based on the parent container currently selected. */
function groupPathsForOptionsScope(
  syncValues: Record<string, unknown> | undefined,
  parentFieldName: string
): { include?: string[]; exclude?: string[] } | undefined {
  if (!syncValues) return undefined;
  const raw = syncValues[parentFieldName];
  if (raw === undefined || raw === null) return undefined;
  if (!isFilterRowValue(raw)) return undefined;
  const op = String(raw.operator || '')
    .trim()
    .toLowerCase();
  const ids = listFilterIds(raw.value);
  if (ids.length === 0 || (parentFieldName === 'site_ids' && ids.length > MAX_SCOPE_SITES)) return undefined;
  // A single-select parent (repository) is saved with `in`, or `is` in older configs.
  if (op === 'in' || op === 'is') return { include: ids };
  if (op === 'not_in') return { exclude: ids };
  return undefined;
}

function listValueUsesObjectEntries(raw: unknown): boolean {
  return (
    Array.isArray(raw) &&
    raw.some((x) => x !== null && typeof x === 'object' && !Array.isArray(x) && 'id' in (x as object))
  );
}

function buildListPersistedValue(
  ids: string[],
  previous: unknown,
  optionList: { value: string; label: string }[]
): unknown {
  const optById = new Map(optionList.map((o) => [o.value, o.label]));
  const prevById = new Map<string, string>();
  if (Array.isArray(previous)) {
    for (const item of previous) {
      if (item && typeof item === 'object' && 'id' in item) {
        const id = String((item as { id: string }).id);
        const lab = (item as { label?: string }).label;
        prevById.set(id, typeof lab === 'string' && lab.trim() ? lab : id);
      } else if (typeof item === 'string' && item) {
        prevById.set(item, item);
      }
    }
  }
  const preferObjects =
    listValueUsesObjectEntries(previous) ||
    ids.some((id) => {
      const lab = prevById.get(id) ?? optById.get(id) ?? id;
      return lab !== id;
    });

  if (preferObjects) {
    return ids.map((id) => ({
      id,
      label: prevById.get(id) ?? optById.get(id) ?? id,
    }));
  }
  return ids;
}

function mergeOptionsWithSelected(
  base: { value: string; label: string }[],
  selectedIds: string[],
  labelsById: Record<string, string>
): { value: string; label: string }[] {
  const m = new Map(base.map((o) => [o.value, o]));
  for (const id of selectedIds) {
    if (!m.has(id)) {
      m.set(id, { value: id, label: labelsById[id] ?? id });
    }
  }
  return Array.from(m.values());
}

function dedupeAppend(
  base: { id: string; label: string }[],
  add: { id: string; label: string }[]
): { id: string; label: string }[] {
  const seen = new Set(base.map((x) => x.id));
  const out = [...base];
  for (const o of add) {
    if (!seen.has(o.id)) {
      seen.add(o.id);
      out.push(o);
    }
  }
  return out.slice(0, MAX_OPTIONS_IN_MEMORY);
}

// ========================================
// Dynamic option loading shared by the multi-select and single-select pickers
// ========================================

type PickerOption = { id: string; label: string };

function useDynamicFilterOptions(
  field: FilterSchemaField,
  connectorId: string | null,
  optionContextGroupPaths?: string[],
  optionExcludeContextGroupPaths?: string[]
) {
  const { t } = useTranslation();
  const isDynamic = field.optionSourceType === 'dynamic';
  const [options, setOptions] = useState<PickerOption[]>([]);
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [emptyMessage, setEmptyMessage] = useState<string | undefined>(undefined);
  /** First page / search refetch — avoids empty list flashing “No results” (legacy autocomplete parity). */
  const [initialLoading, setInitialLoading] = useState(false);
  const appendFetchingRef = useRef(false);
  const requestSeqRef = useRef(0);
  const cursorRef = useRef<string | undefined>(undefined);
  /** Last page fetched for page-based dynamic options (SharePoint, etc.); cursor APIs ignore updates here. */
  const pageRef = useRef(0);
  const searchRef = useRef('');

  const loadOptions = useCallback(
    async (append: boolean) => {
      if (!connectorId || !isDynamic) return;
      if (append && appendFetchingRef.current) return;
      const requestSeq = append ? requestSeqRef.current : requestSeqRef.current + 1;
      if (!append) requestSeqRef.current = requestSeq;
      if (append) appendFetchingRef.current = true;
      if (!append) {
        setInitialLoading(true);
        setOptions([]);
        setHasMore(false);
        setEmptyMessage(undefined);
        pageRef.current = 0;
        cursorRef.current = undefined;
      }
      if (append) setLoadingMore(true);
      try {
        const search = searchRef.current.trim() || undefined;
        const prevCursorForAppend = append ? cursorRef.current : undefined;

        const params: {
          limit: number;
          search?: string;
          page?: number;
          cursor?: string;
          contextGroupPath?: string[];
          excludeContextGroupPath?: string[];
        } = {
          limit: append ? PAGE_LIMIT : INITIAL_LIMIT,
          ...(search ? { search } : {}),
          ...(!append
            ? { page: 1 }
            : prevCursorForAppend
              ? { cursor: prevCursorForAppend }
              : { page: pageRef.current + 1 }),
        };
        if (
          OPTION_SCOPE_PARENT_FIELDS[field.name] &&
          optionContextGroupPaths &&
          optionContextGroupPaths.length > 0
        ) {
          params.contextGroupPath = optionContextGroupPaths;
        }
        if (
          OPTION_SCOPE_PARENT_FIELDS[field.name] &&
          optionExcludeContextGroupPaths &&
          optionExcludeContextGroupPaths.length > 0
        ) {
          params.excludeContextGroupPath = optionExcludeContextGroupPaths;
        }

        let res = await ConnectorsApi.getFilterFieldOptions(connectorId, field.name, params);
        if (requestSeq !== requestSeqRef.current) return;
        // A connector may answer a page with nothing yet and a cursor (it bounds the work of one request, e.g.
        // a folder search across many users). Nothing would appear to scroll, so follow the cursor here.
        let sentCursor = params.cursor;
        for (let hop = 0; hop < EMPTY_PAGE_HOPS; hop += 1) {
          if ((res.options ?? []).length > 0 || !res.hasMore || !res.cursor || res.cursor === sentCursor) break;
          sentCursor = res.cursor;
          const { page: _firstPage, ...rest } = params;
          res = await ConnectorsApi.getFilterFieldOptions(connectorId, field.name, { ...rest, cursor: sentCursor });
          if (requestSeq !== requestSeqRef.current) return;
        }

        const rows = res.options ?? [];
        cursorRef.current = res.cursor;
        if (!append) {
          setEmptyMessage(rows.length === 0 ? res.message : undefined);
        }

        setOptions((prev) => {
          const merged = append ? dedupeAppend(prev, rows) : dedupeAppend([], rows);
          // A cursor answered back unchanged ends the list. A page that adds nothing ends it only when it has no
          // cursor: a connector that bounds each request can answer empty pages for a while and still have matches
          // further on.
          const stuck = Boolean(res.cursor) && res.cursor === sentCursor;
          const noNewRows = append && merged.length === prev.length && !res.cursor;
          const canLoadMore = Boolean(
            res.hasMore && merged.length < MAX_OPTIONS_IN_MEMORY && !noNewRows && !stuck
          );
          setHasMore(canLoadMore);
          return merged;
        });

        if (!append) {
          pageRef.current = res.page || 1;
        } else if (!prevCursorForAppend) {
          pageRef.current = res.page || pageRef.current + 1;
        }
      } catch (error) {
        if (requestSeq !== requestSeqRef.current) return;
        if (!append) {
          setOptions([]);
          setHasMore(false);
          setEmptyMessage(withServerReason(t('workspace.connectors.filters.optionsLoadFailed'), error));
        }
      } finally {
        if (append) appendFetchingRef.current = false;
        setLoadingMore(false);
        if (!append && requestSeq === requestSeqRef.current) setInitialLoading(false);
      }
    },
    // Refs are read inside but omitted from deps so this callback stays stable; adding them would churn consumers.
    [connectorId, field.name, isDynamic, optionContextGroupPaths, optionExcludeContextGroupPaths, t]
  );

  /** Fresh first page (popover opened). */
  const reload = useCallback(() => {
    if (!isDynamic || !connectorId) return;
    searchRef.current = '';
    void loadOptions(false);
  }, [isDynamic, connectorId, loadOptions]);

  const search = useCallback(
    (q: string) => {
      if (!isDynamic || !connectorId) return;
      searchRef.current = q;
      void loadOptions(false);
    },
    [isDynamic, connectorId, loadOptions]
  );

  const loadMore = useCallback(() => {
    if (!isDynamic || !hasMore || loadingMore || !connectorId) return;
    void loadOptions(true);
  }, [isDynamic, hasMore, loadingMore, connectorId, loadOptions]);

  return { isDynamic, options, hasMore, loadingMore, initialLoading, emptyMessage, reload, search, loadMore };
}

/**
 * Labels the pickers looked up for saved values, by filter name, so the section's summary shows the same names as the
 * pickers. Provided by FilterCategoryBlock.
 */
const LookedUpLabelsContext = React.createContext<((fieldName: string, labels: Record<string, string>) => void) | null>(
  null
);

function sameLabels(a: Record<string, string> | undefined, b: Record<string, string>): boolean {
  if (!a) return Object.keys(b).length === 0;
  const keys = Object.keys(b);
  return keys.length === Object.keys(a).length && keys.every((k) => a[k] === b[k]);
}

/**
 * The labels to show for a dynamic filter's saved values. Each saved value is looked up once while the form shows it,
 * so a value saved as a bare ID, or typed in before the filter had a picker, shows a name; a renamed item shows its
 * new name; and a value that names nothing any more says so. Display only: what is saved keeps its own label. A
 * connector that cannot look its values up answers no `missing` list, and the saved labels stay as they are. Values
 * just picked from the list (`freshIds`) already carry a current label and are not looked up.
 */
function useSavedValueLabels(
  field: FilterSchemaField,
  connectorId: string | null,
  savedIds: string[],
  savedLabels: Record<string, string>,
  freshIds: Set<string>
): Record<string, string> {
  const { t } = useTranslation();
  const isDynamic = field.optionSourceType === 'dynamic';
  const askedRef = useRef(new Set<string>());
  const mountedRef = useRef(true);
  const [found, setFound] = useState<Record<string, string>>({});
  const [missing, setMissing] = useState<Set<string>>(() => new Set());

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!isDynamic || !connectorId) return;
    const todo = savedIds
      .filter((id) => !askedRef.current.has(id) && !freshIds.has(id))
      .slice(0, MAX_LABEL_LOOKUP);
    if (todo.length === 0) return;
    for (const id of todo) askedRef.current.add(id);
    ConnectorsApi.getFilterFieldOptions(connectorId, field.name, { ids: todo, limit: PAGE_LIMIT })
      .then((res) => {
        const gone = res.missing;
        if (!mountedRef.current || !Array.isArray(gone)) return;
        setFound((prev) => ({ ...prev, ...Object.fromEntries((res.options ?? []).map((o) => [o.id, o.label])) }));
        setMissing((prev) => new Set([...prev, ...gone]));
      })
      .catch(() => {
        // The saved labels stay; the lookup is tried again the next time the form shows these values.
        for (const id of todo) askedRef.current.delete(id);
      });
  }, [isDynamic, connectorId, field.name, savedIds, freshIds]);

  const lookedUp = useMemo(() => {
    const out = { ...found };
    for (const id of missing) {
      out[id] = t('workspace.connectors.filters.savedValueNotFound', { value: savedLabels[id] ?? id });
    }
    return out;
  }, [savedLabels, found, missing, t]);

  const report = useContext(LookedUpLabelsContext);
  useEffect(() => {
    report?.(field.name, lookedUp);
  }, [report, field.name, lookedUp]);

  return useMemo(() => ({ ...savedLabels, ...lookedUp }), [savedLabels, lookedUp]);
}

// ========================================
// Multi-select (legacy filters parity)
// ========================================

function ConnectorFilterMultiSelect({
  field,
  value,
  onValueChange,
  connectorId,
  portalContainer,
  optionContextGroupPaths,
  optionExcludeContextGroupPaths,
}: {
  field: FilterSchemaField;
  value: unknown;
  onValueChange: (v: unknown) => void;
  connectorId: string | null;
  portalContainer: HTMLElement | null;
  /** Limit repository options to those under these parent containers (GitLab groups / GitHub orgs). */
  optionContextGroupPaths?: string[];
  /** Exclude repository options under these parent containers (sync filter, NOT_IN). */
  optionExcludeContextGroupPaths?: string[];
}) {
  const { t } = useTranslation();
  const selectedIds = useMemo(() => listFilterIds(value), [value]);
  const savedLabels = useMemo(() => listFilterLabelsById(value), [value]);
  const dyn = useDynamicFilterOptions(
    field,
    connectorId,
    optionContextGroupPaths,
    optionExcludeContextGroupPaths
  );
  const freshIds = useMemo(() => new Set(dyn.options.map((o) => o.id)), [dyn.options]);
  const labelsById = useSavedValueLabels(field, connectorId, selectedIds, savedLabels, freshIds);
  const { reload } = dyn;

  const handlePopoverOpen = useCallback(
    (open: boolean) => {
      if (open) reload();
    },
    [reload]
  );

  const staticOpts = useMemo(
    () => staticOptionsList(field).map((o) => ({ value: o.id, label: o.label })),
    [field]
  );
  const mergedStaticOpts = useMemo(
    () => mergeOptionsWithSelected(staticOpts, selectedIds, labelsById),
    [staticOpts, selectedIds, labelsById]
  );
  const dynamicOpts = useMemo(
    () => dyn.options.map((o) => ({ value: o.id, label: o.label })),
    [dyn.options]
  );
  const mergedDynamicOpts = useMemo(
    () => mergeOptionsWithSelected(dynamicOpts, selectedIds, labelsById),
    [dynamicOpts, selectedIds, labelsById]
  );

  const plural = t('workspace.connectors.filters.fieldValues', { field: field.displayName });
  const selectLabel = t('workspace.connectors.filters.selectField', { field: field.displayName });

  if (dyn.isDynamic && !connectorId) {
    return (
      <Text size="1" color="gray">
        {t('workspace.connectors.filters.authenticateForOptions')}
      </Text>
    );
  }

  if (!dyn.isDynamic) {
    return (
      <FilterDropdown
        label={selectLabel}
        triggerTitle={selectLabel}
        icon="filter_list"
        options={mergedStaticOpts}
        selectedValues={selectedIds}
        onSelectionChange={(next) => onValueChange(buildListPersistedValue(next, value, mergedStaticOpts))}
        searchable
        triggerLayout="simple"
        summaryBelowTrigger
        portalContainer={portalContainer}
        popoverContentStyle={{ minWidth: 280, maxWidth: 400, zIndex: 10001 }}
      />
    );
  }

  return (
    <FilterDropdown
      label={selectLabel}
      triggerTitle={selectLabel}
      icon="filter_list"
      options={mergedDynamicOpts}
      selectedValues={selectedIds}
      onSelectionChange={(next) => onValueChange(buildListPersistedValue(next, value, mergedDynamicOpts))}
      searchable
      triggerLayout="simple"
      summaryBelowTrigger
      onSearch={dyn.search}
      onLoadMore={dyn.loadMore}
      isLoadingMore={dyn.loadingMore}
      hasMore={dyn.hasMore}
      emptyMessage={dyn.emptyMessage}
      isLoadingOptions={dyn.initialLoading}
      onPopoverOpenChange={handlePopoverOpen}
      portalContainer={portalContainer}
      popoverContentStyle={{ minWidth: 280, maxWidth: 420, zIndex: 10001 }}
    />
  );
}

// ========================================
// Single-select (SELECT type): dropdown button showing the current choice,
// searchable list, closes on pick. Persists a one-element list so the backend
// keeps the same {id,label}[] shape as the multi-select.
// ========================================

function ConnectorFilterSelect({
  field,
  value,
  onValueChange,
  connectorId,
  portalContainer,
  optionContextGroupPaths,
  optionExcludeContextGroupPaths,
}: {
  field: FilterSchemaField;
  value: unknown;
  onValueChange: (v: unknown) => void;
  connectorId: string | null;
  portalContainer: HTMLElement | null;
  optionContextGroupPaths?: string[];
  optionExcludeContextGroupPaths?: string[];
}) {
  const { t } = useTranslation();
  const selectedIds = useMemo(() => listFilterIds(value).slice(0, 1), [value]);
  const selectedId = selectedIds[0] ?? null;
  const savedLabels = useMemo(() => listFilterLabelsById(value), [value]);
  const dyn = useDynamicFilterOptions(
    field,
    connectorId,
    optionContextGroupPaths,
    optionExcludeContextGroupPaths
  );
  const freshIds = useMemo(() => new Set(dyn.options.map((o) => o.id)), [dyn.options]);
  const labelsById = useSavedValueLabels(field, connectorId, selectedIds, savedLabels, freshIds);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const searchTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const staticOpts = useMemo(() => staticOptionsList(field), [field]);
  const visibleOptions = useMemo((): PickerOption[] => {
    if (dyn.isDynamic) return dyn.options;
    const q = query.trim().toLowerCase();
    return q ? staticOpts.filter((o) => o.label.toLowerCase().includes(q)) : staticOpts;
  }, [dyn.isDynamic, dyn.options, staticOpts, query]);

  const selectedLabel = selectedId
    ? (labelsById[selectedId] ?? visibleOptions.find((o) => o.id === selectedId)?.label ?? selectedId)
    : null;

  const clearSearchTimer = () => {
    if (searchTimerRef.current) {
      clearTimeout(searchTimerRef.current);
      searchTimerRef.current = null;
    }
  };
  useEffect(() => clearSearchTimer, []);

  const handleOpenChange = (next: boolean) => {
    clearSearchTimer();
    setOpen(next);
    if (next) {
      setQuery('');
      dyn.reload();
    }
  };

  const handleQueryChange = (q: string) => {
    setQuery(q);
    if (!dyn.isDynamic) return;
    clearSearchTimer();
    searchTimerRef.current = setTimeout(() => dyn.search(q), 300);
  };

  const handleScroll = () => {
    const el = listRef.current;
    if (!el) return;
    if (el.scrollTop + el.clientHeight >= el.scrollHeight - 40) dyn.loadMore();
  };

  const pick = (opt: PickerOption) => {
    clearSearchTimer();
    onValueChange(buildListPersistedValue([opt.id], value, [{ value: opt.id, label: opt.label }]));
    setOpen(false);
  };

  if (dyn.isDynamic && !connectorId) {
    return (
      <Text size="1" color="gray">
        {t('workspace.connectors.filters.authenticateForOptions')}
      </Text>
    );
  }

  return (
    <Popover.Root open={open} onOpenChange={handleOpenChange}>
      <Popover.Trigger>
        <Button
          type="button"
          variant="outline"
          color="gray"
          size="2"
          title={selectedLabel ?? undefined}
          style={{
            width: '100%',
            minHeight: 32,
            justifyContent: 'space-between',
            gap: 8,
            cursor: 'pointer',
            fontWeight: 400,
            borderRadius: 'var(--radius-2)',
          }}
        >
          <Text
            size="2"
            style={{
              flex: 1,
              minWidth: 0,
              textAlign: 'left',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
              color: selectedLabel ? 'var(--gray-12)' : 'var(--gray-11)',
            }}
          >
            {selectedLabel ?? t('workspace.connectors.filters.selectFieldPlaceholder', { field: field.displayName })}
          </Text>
          <MaterialIcon name="expand_more" size={16} color="var(--gray-11)" style={{ flexShrink: 0 }} />
        </Button>
      </Popover.Trigger>
      <Popover.Content
        side="bottom"
        align="start"
        sideOffset={4}
        style={{ padding: 0, minWidth: 280, maxWidth: 420, zIndex: 10001 }}
        container={portalContainer ?? undefined}
      >
        <Box style={{ padding: 8 }}>
          <TextField.Root
            size="2"
            placeholder={t('workspace.connectors.filters.searchOptions')}
            value={query}
            onChange={(e) => handleQueryChange(e.target.value)}
            autoFocus
          />
        </Box>
        <Box
          ref={listRef}
          role="listbox"
          onScroll={handleScroll}
          style={{ maxHeight: 240, overflowY: 'auto', padding: '0 4px 4px' }}
        >
          {dyn.initialLoading ? (
            <ListSkeleton variant="menu-row" count={5} statusLabel={t('workspace.connectors.filters.loadingOptions')} />
          ) : visibleOptions.length === 0 && dyn.hasMore ? (
            // An empty list does not scroll, so the scroll handler can never ask for the pages still to come.
            <Flex direction="column" align="center" gap="2" style={{ padding: '8px 12px' }}>
              <Text size="2" style={{ color: 'var(--slate-11)' }}>
                {t('filterDropdown.nothingYet')}
              </Text>
              {dyn.loadingMore ? (
                <Spinner size={12} />
              ) : (
                <Button size="1" variant="soft" className="touch-hit" onClick={dyn.loadMore}>
                  {t('filterDropdown.loadMore')}
                </Button>
              )}
            </Flex>
          ) : visibleOptions.length === 0 ? (
            <Text size="2" style={{ color: 'var(--slate-11)', display: 'block', padding: '8px 12px' }}>
              {dyn.emptyMessage ?? t('workspace.connectors.filters.noResults')}
            </Text>
          ) : (
            visibleOptions.map((opt) => {
              const isSelected = opt.id === selectedId;
              return (
                <Box
                  key={opt.id}
                  role="option"
                  aria-selected={isSelected}
                  onClick={() => pick(opt)}
                  onMouseEnter={(e) => {
                    if (!isSelected) e.currentTarget.style.backgroundColor = 'var(--gray-3)';
                  }}
                  onMouseLeave={(e) => {
                    e.currentTarget.style.backgroundColor = isSelected ? 'var(--accent-3)' : 'transparent';
                  }}
                  style={{
                    padding: '8px 12px',
                    cursor: 'pointer',
                    borderRadius: 'var(--radius-1)',
                    backgroundColor: isSelected ? 'var(--accent-3)' : 'transparent',
                  }}
                >
                  <Flex align="center" gap="2">
                    <MaterialIcon
                      name="check"
                      size={14}
                      color="var(--accent-11)"
                      style={{ flexShrink: 0, visibility: isSelected ? 'visible' : 'hidden' }}
                    />
                    <Text
                      size="2"
                      style={{
                        color: isSelected ? 'var(--accent-11)' : 'var(--gray-12)',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {opt.label}
                    </Text>
                  </Flex>
                </Box>
              );
            })
          )}
          {dyn.loadingMore ? (
            <Flex align="center" justify="center" gap="2" style={{ padding: 8 }}>
              <Spinner size={12} />
              <Text size="1" style={{ color: 'var(--slate-11)' }}>
                {t('workspace.connectors.filters.loadingMore')}
              </Text>
            </Flex>
          ) : !dyn.initialLoading && visibleOptions.length > 0 && dyn.hasMore ? (
            // Always offered while more remain: a list too short to scroll never fires the scroll handler.
            <Flex justify="center" style={{ padding: 8 }}>
              <Button size="1" variant="soft" className="touch-hit" onClick={dyn.loadMore}>
                {t('filterDropdown.loadMore')}
              </Button>
            </Flex>
          ) : null}
        </Box>
      </Popover.Content>
    </Popover.Root>
  );
}

// ========================================
// Free-text list (LIST + MANUAL: user types/pastes arbitrary values, e.g. IDs)
// ========================================

function tagItemsFromIds(ids: string[]): TagItem[] {
  return ids.map((id) => ({ id, value: id }));
}

// Folder paths may contain spaces and commas, so they can't be split on them.
const FREE_TEXT_FILTER_NAMES = new Set(['folder_paths']);

const FOLDER_PATHS_FIELD = 'folder_paths';

/** How the Folders filter of a connector that takes patterns reads them, under its field. */
function FolderPatternHelp({ field }: { field: FilterSchemaField }) {
  const { t } = useTranslation();
  if (field.name !== FOLDER_PATHS_FIELD || !field.folderWildcards) return null;
  const muted = { color: 'var(--gray-11)', lineHeight: 1.55 };
  return (
    <Flex direction="column" gap="1" data-testid="folder-pattern-help">
      <Text size="1" style={muted}>
        {t('workspace.connectors.filters.folderPaths.help')}
      </Text>
      <Box asChild style={{ margin: 0, paddingInlineStart: 18 }}>
        <ul>
          {(['oneLevel', 'anyDepth', 'exclude'] as const).map((example) => (
            <li key={example}>
              <Text size="1" style={muted}>
                {t(`workspace.connectors.filters.folderPaths.examples.${example}`)}
              </Text>
            </li>
          ))}
        </ul>
      </Box>
      <Text size="1" style={muted}>
        {field.pathStyle === 'windows'
          ? t('workspace.connectors.filters.folderPaths.caseInsensitive')
          : t('workspace.connectors.filters.folderPaths.caseSensitive')}
      </Text>
    </Flex>
  );
}

function ConnectorFilterTagInput({
  field,
  value,
  operator,
  onValueChange,
}: {
  field: FilterSchemaField;
  value: unknown;
  /** The row's operator, which some folder checks depend on (Exclude of the whole store). */
  operator?: string;
  onValueChange: (v: unknown) => void;
}) {
  const { t } = useTranslation();
  // Tags live in local state (not re-derived from `value` on every render) so that
  // transient per-tag UI state (isHighlighted for backspace-to-delete, isEditing for
  // click-to-edit) survives across renders — mirrors invite-users-sidebar's TagInput usage.
  const [tags, setTags] = useState<TagItem[]>(() => tagItemsFromIds(listFilterIds(value)));

  // Re-sync only when the persisted value diverges from what we last committed (e.g. the
  // filter row was reset/reloaded externally). Our own commits round-trip to the same ids,
  // so this intentionally does not fire on every isHighlighted/isEditing-only local change.
  useEffect(() => {
    const incomingIds = listFilterIds(value);
    const currentIds = tags.map((t) => t.value);
    const sameContent =
      incomingIds.length === currentIds.length &&
      incomingIds.every((id, i) => id === currentIds[i]);
    if (!sameContent) {
      setTags(tagItemsFromIds(incomingIds));
    }
    // Only re-sync in response to external `value` changes, not our own local tag edits.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value]);

  const handleTagsChange = (next: TagItem[]) => {
    setTags(next);
    onValueChange(next.map((t) => t.value));
  };

  // Only a value typed in this panel is checked: one saved before (its id is its value) keeps
  // syncing as it did, and the server never refuses a save that keeps it.
  const checksFolders = field.name === FOLDER_PATHS_FIELD;
  const problemOf = (tag: TagItem) =>
    checksFolders && tag.id !== tag.value
      ? folderPathProblems(tag.value, {
          exclude: operator === 'not_in',
          pathStyle: field.pathStyle,
          wildcards: field.folderWildcards,
        })[0]
      : undefined;
  const shown = checksFolders ? tags.map((tag) => ({ ...tag, isValid: problemOf(tag) === undefined })) : tags;
  const firstBad = shown.find((tag) => tag.isValid === false);
  const firstProblem = firstBad ? problemOf(firstBad) : undefined;
  const error = firstBad && firstProblem ? t(FOLDER_PATH_PROBLEM_KEYS[firstProblem], { value: firstBad.value }) : undefined;
  const fileTypeHint =
    checksFolders && field.folderWildcards && tags.some((tag) => tag.id !== tag.value && looksLikeAFileType(tag.value));

  return (
    <Flex direction="column" gap="1">
      <TagInput
        tags={shown}
        onTagsChange={handleTagsChange}
        placeholder={t('workspace.connectors.filters.addFieldValue', { field: field.displayName })}
        freeText={FREE_TEXT_FILTER_NAMES.has(field.name)}
        error={error}
      />
      {fileTypeHint && !error ? (
        <Text size="1" style={{ color: 'var(--gray-11)' }}>
          {t('workspace.connectors.filters.folderPaths.notFiles')}
        </Text>
      ) : null}
    </Flex>
  );
}

// ========================================
// Manual indexing (legacy UI: own section, not under “Indexing filters”)
// ========================================

function ManualIndexingSection({
  field,
  readOnly = false,
}: {
  field: FilterSchemaField;
  readOnly?: boolean;
}) {
  const { t } = useTranslation();
  const toggleId = useId();
  const { formData, setFilterFormValue } = useConnectorsStore();
  const raw = formData.filters.indexing[field.name];

  useEffect(() => {
    if (raw !== undefined && raw !== null) return;
    const initial = getRow(field, undefined);
    setFilterFormValue('indexing', field.name, {
      operator: initial.operator,
      value: initial.value,
      type: field.filterType || initial.type,
    });
  }, [field, raw, setFilterFormValue]);

  const row = getRow(field, raw);
  const checked = row.value === true || row.value === 'true';
  const setChecked = (next: boolean) =>
    setFilterFormValue('indexing', field.name, {
      operator: defaultFilterOperator(field),
      value: next,
      type: field.filterType ?? 'boolean',
    });

  return (
    <Box
      className={readOnly ? undefined : 'filter-card-hover'}
      onClick={readOnly ? undefined : () => setChecked(!checked)}
      style={{
        cursor: readOnly ? undefined : 'pointer',
        padding: 16,
        backgroundColor: 'var(--olive-2)',
        borderRadius: 'var(--radius-2)',
        border: '1px solid var(--olive-3)',
      }}
    >
      <Flex align="start" justify="between" gap="4" wrap="wrap">
        <Flex direction="column" gap="2" style={{ flex: 1, minWidth: 0 }}>
          <Flex align="center" gap="2" wrap="wrap">
            <Box
              style={{
                padding: 6,
                borderRadius: 'var(--radius-2)',
                background: 'var(--green-3)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                flexShrink: 0,
              }}
            >
              <MaterialIcon name="tune" size={16} color="var(--green-11)" />
            </Box>
            <Flex align="center" gap="1" wrap="wrap" style={{ minWidth: 0 }}>
              <Text id={`${toggleId}-label`} size="3" weight="medium" style={{ color: 'var(--gray-12)' }}>
                {field.displayName}
              </Text>
              <HelpTooltip content={t('workspace.connectors.filters.manualIndexingTooltip')}>
                <IconButton
                  type="button"
                  size="1"
                  variant="ghost"
                  color="gray"
                  aria-label={t('workspace.connectors.filters.manualIndexingInfo')}
                  onClick={(e) => e.stopPropagation()}
                  style={{ cursor: 'help', flexShrink: 0, marginLeft: 'var(--space-1)' }}
                >
                  <MaterialIcon name="info" size={16} color="var(--gray-11)" />
                </IconButton>
              </HelpTooltip>
            </Flex>
          </Flex>
          {field.description ? (
            <Text id={`${toggleId}-help`} size="1" style={{ color: 'var(--gray-11)', lineHeight: 1.55 }}>
              {field.description}
            </Text>
          ) : null}
        </Flex>
        <Switch
          color="jade"
          size="2"
          aria-labelledby={`${toggleId}-label`}
          aria-describedby={field.description ? `${toggleId}-help` : undefined}
          checked={checked}
          disabled={readOnly}
          onClick={(e) => e.stopPropagation()}
          style={{ cursor: readOnly ? undefined : 'pointer' }}
          onCheckedChange={setChecked}
        />
      </Flex>
    </Box>
  );
}

// ========================================
// FiltersSection
// ========================================

export function FiltersSection({ readOnly = false }: { readOnly?: boolean }) {
  const { t } = useTranslation();
  const { connectorSchema, panelConnectorId, formData, setFilterFormValue } = useConnectorsStore();

  const syncFields = useMemo(
    () => connectorSchema?.filters?.sync?.schema?.fields ?? [],
    [connectorSchema]
  );
  const indexingFieldsAll = useMemo(
    () => connectorSchema?.filters?.indexing?.schema?.fields ?? [],
    [connectorSchema]
  );
  const manualIndexingField = useMemo(
    () => indexingFieldsAll.find((f) => f.name === MANUAL_INDEXING_FIELD_NAME) ?? null,
    [indexingFieldsAll]
  );
  const indexingFields = useMemo(
    () => indexingFieldsAll.filter((f) => f.name !== MANUAL_INDEXING_FIELD_NAME),
    [indexingFieldsAll]
  );

  const [activeSync, setActiveSync] = useState<string[]>([]);
  const [activeIndexing, setActiveIndexing] = useState<string[]>([]);

  // With manual indexing on, records are indexed only when chosen, so the per-type switches do not apply
  const manualIndexingRaw = manualIndexingField ? formData.filters.indexing[manualIndexingField.name] : undefined;
  const manualIndexingOn = manualIndexingField
    ? (() => {
        const v = getRow(manualIndexingField, manualIndexingRaw).value;
        return v === true || v === 'true';
      })()
    : false;

  useEffect(() => {
    if (!panelConnectorId || !connectorSchema) {
      setActiveSync([]);
      setActiveIndexing([]);
      return;
    }
    const { formData: snapshotForm, setFilterFormValue: patchFilter } = useConnectorsStore.getState();

    // Every indexing schema field gets default operator/value in form state, EXCEPT:
    //  - datetime fields with no explicit defaultOperator (operators[0] = "last_7_days"
    //    would pass isMeaningfulFilterRow and cause spurious auto-selection)
    //  - boolean fields with no explicit defaultValue (booleanDefaultValue() falls back
    //    to false; hasActiveFilterRow sees the implicit "is" operator and shows the row
    //    even when no real default was intended — operator "is" is always implicit for
    //    booleans so only defaultValue determines whether to auto-show).
    for (const field of indexingFields) {
      const key = field.name;
      const existing = snapshotForm.filters.indexing[key];
      if (existing === undefined || existing === null) {
        if (field.filterType === 'datetime' && !field.defaultOperator?.trim()) continue;
        if (field.filterType === 'boolean' && typeof field.defaultValue !== 'boolean') continue;
        const row = getRow(field, undefined);
        patchFilter('indexing', key, {
          operator: row.operator,
          value: row.value,
          type: field.filterType || row.type,
        });
      }
    }

    // Sync filters: seed from schema defaults if not already present in saved config.
    // Guards for datetime AND boolean: skip fields with no explicit defaultOperator/defaultValue
    // so the operators[0] / booleanDefaultValue(false) fallbacks don't cause spurious
    // auto-selection. Indexing booleans keep legacy always-on behaviour (no guard there).
    for (const field of syncFields) {
      const key = field.name;
      const existing = snapshotForm.filters.sync[key];
      // null means the user cleared it, but a required field cannot stay cleared:
      // the connector cannot be saved or enabled without it, so seed it again.
      if (existing === undefined || (existing === null && field.required)) {
        if (field.filterType === 'datetime' && !field.defaultOperator?.trim()) continue;
        // Boolean: skip unless backend explicitly provided a defaultValue (true or false).
        // booleanDefaultValue() silently falls back to false which makes isMeaningfulFilterRow
        // return true even with no real default, causing the filter to appear auto-selected.
        if (field.filterType === 'boolean' && typeof field.defaultValue !== 'boolean') continue;
        const row = getRow(field, undefined);
        patchFilter('sync', key, {
          operator: row.operator,
          value: row.value,
          type: field.filterType || row.type,
        });
      }
      // Skip if existing === null (explicitly removed by user)
    }

    const { formData: fd } = useConnectorsStore.getState();
    const seedSync = (fields: FilterSchemaField[], vals: Record<string, unknown>) =>
      fields.filter((f) => isMeaningfulFilterRow(f, vals[f.name])).map((f) => f.name);
    // Datetime indexing filters are only auto-selected when they have a real saved value
    // or a last_* relative operator — matching the same strictness as sync filters.
    // All other indexing filter types (boolean, list, string) keep the legacy always-on
    // behaviour via hasActiveFilterRow (operator presence is enough for those).
    const seedIndexingActive = (fields: FilterSchemaField[], vals: Record<string, unknown>) =>
      fields.filter((f) => {
        if (f.filterType === 'datetime') return isMeaningfulFilterRow(f, vals[f.name]);
        return hasActiveFilterRow(vals[f.name]);
      }).map((f) => f.name);

    // Required sync filters are on screen from the start, value or not, so the user
    // sees what the connector needs instead of finding it under "Add filter".
    const requiredSync = syncFields.filter((f) => f.required).map((f) => f.name);
    setActiveSync([
      ...requiredSync,
      ...seedSync(syncFields, fd.filters.sync).filter((n) => !requiredSync.includes(n)),
    ]);
    setActiveIndexing(seedIndexingActive(indexingFields, fd.filters.indexing));
  }, [panelConnectorId, connectorSchema, syncFields, indexingFields]);

  if (syncFields.length === 0 && indexingFields.length === 0 && !manualIndexingField) {
    return null;
  }

  return (
    // `fieldset[disabled]` disables every nested control and drops it from the
    // tab order, which the individual filter inputs have no prop for. It is not
    // enough on its own: a fieldset-disabled button still receives `pointerdown`,
    // and Radix's dropdown/select triggers open on `pointerdown`, not `click`.
    <fieldset
      disabled={readOnly}
      style={{
        border: 0,
        margin: 0,
        padding: 0,
        minWidth: 0,
        opacity: readOnly ? 0.6 : 1,
        pointerEvents: readOnly ? 'none' : undefined,
      }}
    >
      <Flex direction="column" gap="5">
        {/* Indented to line up with the text inside the cards below */}
        <Flex direction="column" gap="1" style={{ padding: '0 17px' }}>
          <Text size="3" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {t('workspace.connectors.filters.title')}
          </Text>
          <Text size="1" style={{ color: 'var(--gray-11)' }}>
            {t('workspace.connectors.filters.description')}
          </Text>
        </Flex>

        {syncFields.length > 0 && (
          <FilterCategoryBlock
            title={t('workspace.connectors.filters.syncTitle')}
            description={t('workspace.connectors.filters.syncDescription')}
            section="sync"
            fields={syncFields}
            values={formData.filters.sync}
            activeFieldNames={activeSync}
            setActiveFieldNames={setActiveSync}
            connectorId={panelConnectorId}
            onChange={setFilterFormValue}
            readOnly={readOnly}
          />
        )}

        {indexingFields.length > 0 && (
          <FilterCategoryBlock
            title={t('workspace.connectors.filters.indexingTitle')}
            description={t('workspace.connectors.filters.indexingDescription')}
            section="indexing"
            fields={indexingFields}
            values={formData.filters.indexing}
            activeFieldNames={activeIndexing}
            setActiveFieldNames={setActiveIndexing}
            connectorId={panelConnectorId}
            onChange={setFilterFormValue}
            showConfiguredPreview={false}
            readOnly={readOnly}
            rowsDisabled={manualIndexingOn}
            topSlot={manualIndexingField ? <ManualIndexingSection field={manualIndexingField} readOnly={readOnly} /> : undefined}
          />
        )}

        {/* No indexing filters to put it in: keep the toggle on its own */}
        {manualIndexingField && indexingFields.length === 0 ? (
          <ManualIndexingSection field={manualIndexingField} readOnly={readOnly} />
        ) : null}
      </Flex>
    </fieldset>
  );
}

function FilterCategoryBlock({
  title,
  section,
  fields,
  values,
  activeFieldNames,
  setActiveFieldNames,
  connectorId,
  onChange: onChangeRaw,
  showConfiguredPreview = true,
  readOnly = false,
  topSlot,
  rowsDisabled = false,
  description,
}: {
  title: string;
  /** One line under the title saying what this group does. */
  description?: string;
  section: FilterSection;
  fields: FilterSchemaField[];
  values: Record<string, unknown>;
  activeFieldNames: string[];
  setActiveFieldNames: React.Dispatch<React.SetStateAction<string[]>>;
  connectorId: string | null;
  onChange: (section: FilterSection, name: string, value: unknown) => void;
  /** Green summary chips; hidden for indexing filters (legacy + less clutter). */
  showConfiguredPreview?: boolean;
  readOnly?: boolean;
  /** Rendered first inside the card, above the filter rows. */
  topSlot?: React.ReactNode;
  /** Greys out and locks the filter rows (not topSlot). */
  rowsDisabled?: boolean;
}) {
  const { t } = useTranslation();
  const panelBodyPortal = useContext(WorkspaceRightPanelBodyPortalContext);
  const [lookedUpLabels, setLookedUpLabels] = useState<Record<string, Record<string, string>>>({});
  const reportLookedUpLabels = useCallback((fieldName: string, labels: Record<string, string>) => {
    setLookedUpLabels((prev) => (sameLabels(prev[fieldName], labels) ? prev : { ...prev, [fieldName]: labels }));
  }, []);
  const [expanded, setExpanded] = useState(true);
  const bodyId = useId();
  /** Indexing filters are always-on (legacy); sync filters stay add/remove. */
  const allowRemoveFilter = section === 'sync' && !readOnly;

  // A branch picked for the old repository must not be saved against a new one.
  const onChange = (changedSection: FilterSection, name: string, value: unknown) => {
    onChangeRaw(changedSection, name, value);
    const dependents = changedSection === 'sync' ? CLEARED_ON_PARENT_CHANGE[name] : undefined;
    if (!dependents) return;
    const before = rowIds(values[name]);
    const after = rowIds(value);
    if (before.length === after.length && before.every((id, i) => id === after[i])) return;
    for (const dep of dependents) {
      if (values[dep] === undefined || values[dep] === null) continue;
      onChangeRaw('sync', dep, null);
      setActiveFieldNames((prev) => prev.filter((n) => n !== dep));
    }
  };
  const availableToAdd = allowRemoveFilter
    ? fields.filter((f) => !f.required && !activeFieldNames.includes(f.name))
    : [];

  /**
   * Filters that are not set but still limit the sync: the connector applies the
   * schema's `fallbackOperator` instead. Without this line, clearing such a filter
   * would remove its card and help text, and the limit would be invisible.
   */
  const unsetFallbackFields = fields.filter(
    (f) => Boolean(f.fallbackOperator?.trim()) && !activeFieldNames.includes(f.name)
  );

  const addField = (fieldName: string) => {
    if (readOnly) return;
    const field = fields.find((f) => f.name === fieldName);
    if (!field) return;
    setActiveFieldNames((prev) => [...prev, fieldName]);
    const row = getRow(field, undefined);
    onChange(section, field.name, {
      operator: row.operator,
      value: row.value,
      type: field.filterType || row.type,
    });
  };

  const removeField = (fieldName: string) => {
    if (readOnly) return;
    setActiveFieldNames((prev) => prev.filter((n) => n !== fieldName));
    // Set null (not undefined) to distinguish "explicitly removed" from "never configured"
    onChange(section, fieldName, null);
  };

  type FilterPreviewItem =
    | {
        name: string;
        kind: 'list';
        fieldLabel: string;
        operatorLabel: string;
        valueLabels: string[];
      }
    | { name: string; kind: 'single'; chipLine: string };

  const configuredPreviewItems = useMemo((): FilterPreviewItem[] => {
    return activeFieldNames
      .map((name) => {
        const field = fields.find((f) => f.name === name);
        if (!field) return null;
        const raw = values[name];
        if (!isMeaningfulFilterRow(field, raw)) return null;
        const row = getRow(field, raw);
        if (isListLikeField(field)) {
          const ids = listFilterIds(row.value);
          const byId = { ...listFilterLabelsById(row.value), ...(lookedUpLabels[name] ?? {}) };
          const valueLabels = ids.map((id) => byId[id] || id);
          return {
            name,
            kind: 'list' as const,
            fieldLabel: field.displayName,
            operatorLabel: formatOperatorLabel(row.operator, t),
            valueLabels,
          };
        }
        return {
          name,
          kind: 'single' as const,
          chipLine: `${field.displayName}: ${summarizeCommittedFilter(field, row, section, t, lookedUpLabels[name])}`,
        };
      })
      .filter((x): x is FilterPreviewItem => x !== null);
  }, [activeFieldNames, fields, section, values, t, lookedUpLabels]);

  const block = (
    <Box
      style={{
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-2)',
        padding: 16,
        backgroundColor: 'var(--olive-2)',
      }}
    >
      <Flex
        align="center"
        justify="between"
        gap="3"
        className="filter-header-hover"
        onClick={() => setExpanded((v) => !v)}
        style={{
          cursor: 'pointer',
          padding: '6px 8px',
          margin: expanded ? '-6px -8px 8px' : '-6px -8px -6px',
          transition: 'margin 200ms ease, background-color 150ms ease',
        }}
      >
        <Flex
          align="start"
          gap="2"
          role="button"
          tabIndex={0}
          aria-expanded={expanded}
          aria-controls={bodyId}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              setExpanded((v) => !v);
            }
          }}
          style={{ flex: 1, minWidth: 0, userSelect: 'none' }}
        >
          <MaterialIcon
            name="expand_more"
            size={20}
            color="var(--gray-11)"
            style={{ flexShrink: 0, marginTop: 1, transition: 'transform 200ms ease', transform: expanded ? 'none' : 'rotate(-90deg)' }}
          />
          <Flex direction="column" gap="1" style={{ flex: 1, minWidth: 0 }}>
          <Text size="3" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {title}
          </Text>
          {description ? (
            <Text size="1" style={{ color: 'var(--gray-11)', lineHeight: 1.55 }}>
              {description}
            </Text>
          ) : null}
          </Flex>
        </Flex>
        {availableToAdd.length > 0 && expanded ? (
          <span onClick={(e) => e.stopPropagation()} style={{ display: 'inline-flex' }}>
          <DropdownMenu.Root>
            <DropdownMenu.Trigger>
              <Button type="button" size="1" variant="soft" color="green" style={{ cursor: 'pointer' }}>
                <MaterialIcon name="add" size={14} color="var(--green-11)" />
                {t('workspace.connectors.filters.add')}
              </Button>
            </DropdownMenu.Trigger>
            <DropdownMenu.Content
              size="1"
              variant="soft"
              style={{ zIndex: 10001, minWidth: 220 }}
              container={panelBodyPortal ?? undefined}
            >
              {availableToAdd.map((f) => (
                <DropdownMenu.Item key={f.name} onSelect={() => addField(f.name)} style={{ cursor: 'pointer' }}>
                  {f.displayName}
                </DropdownMenu.Item>
              ))}
            </DropdownMenu.Content>
          </DropdownMenu.Root>
          </span>
        ) : null}
      </Flex>

      <div id={bodyId} style={{ display: 'grid', gridTemplateRows: expanded ? '1fr' : '0fr', transition: 'grid-template-rows 220ms ease' }}>
      <div style={{ overflow: expanded ? 'visible' : 'hidden', minHeight: 0, visibility: expanded ? 'visible' : 'hidden', transition: expanded ? 'none' : 'visibility 0s 220ms' }}>
      {showConfiguredPreview ? (
        configuredPreviewItems.length > 0 ? (
          <Flex direction="column" gap="3" style={{ marginBottom: 14 }}>
            {configuredPreviewItems.map((item) =>
              item.kind === 'list' ? (
                <Box key={item.name} style={{ width: '100%', minWidth: 0 }}>
                  <Text
                    size="1"
                    weight="medium"
                    style={{ color: 'var(--gray-11)', display: 'block', marginBottom: 8, lineHeight: 1.4 }}
                  >
                    {item.fieldLabel} · {item.operatorLabel}
                  </Text>
                  <Flex wrap="wrap" gap="2" align="start">
                    {item.valueLabels.map((text, idx) => (
                      <Badge
                        key={`${item.name}-${idx}`}
                        size="1"
                        color="green"
                        variant="soft"
                        radius="full"
                        title={text}
                        style={{
                          whiteSpace: 'normal',
                          wordBreak: 'break-word',
                          maxWidth: '100%',
                          height: 'auto',
                          textAlign: 'left',
                          lineHeight: 1.35,
                          padding: '6px 10px',
                        }}
                      >
                        {text}
                      </Badge>
                    ))}
                  </Flex>
                </Box>
              ) : (
                <Badge
                  key={item.name}
                  size="1"
                  color="green"
                  variant="soft"
                  radius="full"
                  title={item.chipLine}
                  style={{
                    width: 'fit-content',
                    maxWidth: '100%',
                    whiteSpace: 'normal',
                    wordBreak: 'break-word',
                    height: 'auto',
                    textAlign: 'left',
                    lineHeight: 1.35,
                    padding: '6px 10px',
                  }}
                >
                  {item.chipLine}
                </Badge>
              )
            )}
          </Flex>
        ) : activeFieldNames.length > 0 ? (
          <Text size="1" color="gray" style={{ marginBottom: 14, paddingLeft: 28 }}>
            {t('workspace.connectors.filters.incomplete')}
          </Text>
        ) : unsetFallbackFields.length > 0 ? (
          // "No filters yet" reads as "no limit"; the fallback line below says
          // what the connector syncs instead.
          null
        ) : (
          <Text size="1" color="gray" style={{ marginBottom: 14, paddingLeft: 28 }}>
            {t('workspace.connectors.filters.empty')}
          </Text>
        )
      ) : null}

      {unsetFallbackFields.length > 0 ? (
        <Flex direction="column" gap="3" style={{ marginBottom: 14 }}>
          {unsetFallbackFields.map((field) => (
            <Flex key={field.name} direction="column" gap="1">
              <Badge
                size="1"
                color="gray"
                variant="soft"
                radius="full"
                style={{
                  width: 'fit-content',
                  maxWidth: '100%',
                  whiteSpace: 'normal',
                  wordBreak: 'break-word',
                  height: 'auto',
                  textAlign: 'left',
                  lineHeight: 1.35,
                  padding: '6px 10px',
                }}
              >
                {t('workspace.connectors.filters.unsetFallback', {
                  field: field.displayName,
                  value: formatOperatorLabel(field.fallbackOperator ?? '', t),
                })}
              </Badge>
              {field.description ? (
                <Text size="1" style={{ color: 'var(--gray-11)', lineHeight: 1.55 }}>
                  {field.description}
                </Text>
              ) : null}
            </Flex>
          ))}
        </Flex>
      ) : null}

      <Flex direction="column" gap="4">
        {topSlot}
        {activeFieldNames.length === 0 ? null : (
          // A disabled fieldset locks every control inside; pointer events too, as Radix triggers open on pointerdown
          <fieldset
            disabled={rowsDisabled}
            style={{
              border: 0,
              margin: 0,
              padding: 0,
              minWidth: 0,
              display: 'flex',
              flexDirection: 'column',
              gap: 'var(--space-4)',
              opacity: rowsDisabled ? 0.5 : 1,
              pointerEvents: rowsDisabled ? 'none' : undefined,
              transition: 'opacity 150ms ease',
            }}
          >
            {activeFieldNames.map((name) => {
              const field = fields.find((f) => f.name === name);
              if (!field) return null;
              return (
                <FilterFieldRow
                  key={name}
                  field={field}
                  section={section}
                  row={getRow(field, values[field.name])}
                  connectorId={connectorId}
                  onChange={onChange}
                  onClear={() => removeField(field.name)}
                  allowClear={allowRemoveFilter && !field.required}
                  allSyncValues={section === 'sync' ? values : undefined}
                />
              );
            })}
          </fieldset>
        )}
      </Flex>
      </div>
      </div>
    </Box>
  );

  return <LookedUpLabelsContext.Provider value={reportLookedUpLabels}>{block}</LookedUpLabelsContext.Provider>;
}

function FilterFieldRow({
  field,
  section,
  row,
  connectorId,
  onChange,
  onClear,
  allowClear = true,
  allSyncValues,
}: {
  field: FilterSchemaField;
  section: FilterSection;
  row: FilterRowValue;
  connectorId: string | null;
  onChange: (section: FilterSection, name: string, value: unknown) => void;
  onClear: () => void;
  allowClear?: boolean;
  /** Full sync filter form values (used to scope a repo picker by its parent container filter). */
  allSyncValues?: Record<string, unknown>;
}) {
  const { t } = useTranslation();
  const toggleId = useId();
  const panelBodyPortal = useContext(WorkspaceRightPanelBodyPortalContext);
  const operators = useMemo(() => {
    const fromSchema = field.operators?.filter((o) => o && o.trim()) ?? [];
    const current = row.operator?.trim() ?? '';
    if (fromSchema.length > 0) {
      // Saved config may use operators not listed in schema (e.g. API `equals` vs schema `is` / `is_not`).
      if (current && !fromSchema.includes(current)) {
        return [current, ...fromSchema];
      }
      return fromSchema;
    }
    if (current) return [current];
    if (field.defaultOperator?.trim()) return [field.defaultOperator];
    return [] as string[];
  }, [field.operators, field.defaultOperator, row.operator]);

  const selectField = isSelectField(field);
  const listLike = isListLikeField(field);
  const freeTextList = isFreeTextListField(field);
  const isBooleanField = field.filterType === 'boolean';
  const optionsScopeParentField = optionsScopeParent(field.name, allSyncValues);
  const projectOptionsScope =
    section === 'sync' && optionsScopeParentField
      ? groupPathsForOptionsScope(allSyncValues, optionsScopeParentField)
      : undefined;

  const commit = (next: FilterRowValue) => {
    const trimmedOp = next.operator?.trim();
    if (!isBooleanField && !trimmedOp) {
      if (allowClear) {
        onClear();
        return;
      }
    }
    const op = trimmedOp || defaultFilterOperator(field);
    onChange(section, field.name, {
      operator: op,
      value: next.value,
      type: field.filterType || next.type,
    });
  };

  const cardShell: React.CSSProperties = {
    padding: 14,
    borderRadius: 'var(--radius-2)',
    border: '1px solid var(--olive-3)',
    backgroundColor: 'var(--color-surface)',
    width: '100%',
    boxSizing: 'border-box',
  };

  if (selectField) {
    return (
      <Box style={cardShell}>
        <Flex direction="column" gap="3">
          <Flex align="center" justify="between" gap="2" wrap="wrap">
            <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
              {field.displayName}
              {field.required && <Text color="red" size="2"> *</Text>}
            </Text>
            {allowClear ? (
              <Button type="button" size="1" variant="ghost" color="gray" onClick={onClear} style={{ cursor: 'pointer' }}>
                <MaterialIcon name="close" size={14} color="var(--gray-11)" />
                {t('common.clear')}
              </Button>
            ) : null}
          </Flex>
          {field.description ? (
            <Text size="1" style={{ color: 'var(--gray-11)', lineHeight: 1.55 }}>
              {field.description}
            </Text>
          ) : null}
          <ConnectorFilterSelect
            field={field}
            value={row.value}
            onValueChange={(v) =>
              commit({ ...row, operator: defaultFilterOperator(field), value: v })
            }
            connectorId={connectorId}
            portalContainer={panelBodyPortal}
            optionContextGroupPaths={projectOptionsScope?.include}
            optionExcludeContextGroupPaths={projectOptionsScope?.exclude}
          />
        </Flex>
      </Box>
    );
  }

  if (isBooleanField) {
    const checked = row.value === true || row.value === 'true';
    return (
      <Box
        className="filter-card-hover"
        style={{ ...cardShell, cursor: 'pointer' }}
        onClick={() =>
          commit({ ...row, operator: defaultFilterOperator(field), value: !checked })
        }
      >
        <Flex align="start" gap="3" style={{ width: '100%' }}>
          <Checkbox
            onClick={(e) => e.stopPropagation()}
            checked={checked}
            onCheckedChange={(v) =>
              commit({
                ...row,
                operator: defaultFilterOperator(field),
                value: v === true,
              })
            }
            aria-labelledby={`${toggleId}-label`}
            aria-describedby={field.description ? `${toggleId}-help` : undefined}
            style={{ flexShrink: 0, cursor: 'pointer', marginTop: 2 }}
          />
          <Flex direction="column" gap="1" style={{ flex: 1, minWidth: 0 }}>
            <Text id={`${toggleId}-label`} size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
              {field.displayName}
            </Text>
            {field.description ? (
              <Text id={`${toggleId}-help`} size="1" style={{ color: 'var(--gray-11)', lineHeight: 1.55 }}>
                {field.description}
              </Text>
            ) : null}
          </Flex>
        </Flex>
      </Box>
    );
  }

  return (
    <Box style={cardShell}>
      <Flex direction="column" gap="3">
        <Flex align="center" justify="between" gap="2" wrap="wrap">
          <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {field.displayName}
          </Text>
          {allowClear ? (
            <Button type="button" size="1" variant="ghost" color="gray" onClick={onClear} style={{ cursor: 'pointer' }}>
              <MaterialIcon name="close" size={14} color="var(--gray-11)" />
              {t('common.clear')}
            </Button>
          ) : null}
        </Flex>
        {field.description ? (
          <Text size="1" style={{ color: 'var(--gray-11)', lineHeight: 1.55 }}>
            {field.description}
          </Text>
        ) : null}
        <FolderPatternHelp field={field} />

        <Box
          style={{
            display: 'flex',
            flexDirection: 'row',
            flexWrap: 'wrap',
            gap: '12px 16px',
            width: '100%',
            alignItems: 'flex-start',
          }}
        >
          <Box
            style={{
              flex: '0 1 220px',
              minWidth: 0,
              maxWidth: '100%',
              width: 220,
              display: 'flex',
              flexDirection: 'column',
              gap: 8,
            }}
          >
            <Text size="1" weight="medium" style={{ color: 'var(--gray-11)' }}>
              {t('workspace.connectors.filters.operator')}
            </Text>
            {operators.length > 0 ? (
              <Select.Root
                value={row.operator || undefined}
                onValueChange={(nextOperator) => {
                  if (field.filterType === 'datetime') {
                    commit({
                      ...row,
                      operator: nextOperator,
                      value: coerceDatetimePersistedForOperator(nextOperator, row.value),
                    });
                    return;
                  }
                  commit({ ...row, operator: nextOperator });
                }}
              >
                <Select.Trigger placeholder={t('workspace.connectors.filters.chooseOperator')} style={{ width: '100%', height: 32 }} />
                <Select.Content
                  position="popper"
                  style={{ zIndex: 10000 }}
                  container={panelBodyPortal ?? undefined}
                >
                  {operators.map((op) => (
                    <Select.Item key={op} value={op}>
                      {formatOperatorLabel(op, t)}
                    </Select.Item>
                  ))}
                </Select.Content>
              </Select.Root>
            ) : (
              <input
                type="text"
                value={row.operator}
                onChange={(e) => commit({ ...row, operator: e.target.value })}
                placeholder={t('workspace.connectors.filters.operator')}
                style={inputLike}
              />
            )}
          </Box>

          <Box
            style={{
              flex: '1 1 280px',
              minWidth: 0,
              maxWidth: '100%',
              display: 'flex',
              flexDirection: 'column',
              gap: 8,
            }}
          >
            <Text size="1" weight="medium" style={{ color: 'var(--gray-11)' }}>
              {listLike
                ? field.displayName
                : field.filterType === 'datetime'
                  ? field.displayName
                  : t('workspace.connectors.filters.value')}
            </Text>
            {freeTextList ? (
              <ConnectorFilterTagInput
                field={field}
                value={row.value}
                operator={row.operator}
                onValueChange={(v) => commit({ ...row, value: v })}
              />
            ) : listLike ? (
              <ConnectorFilterMultiSelect
                field={field}
                value={row.value}
                onValueChange={(v) => commit({ ...row, value: v })}
                connectorId={connectorId}
                portalContainer={panelBodyPortal}
                optionContextGroupPaths={projectOptionsScope?.include}
                optionExcludeContextGroupPaths={projectOptionsScope?.exclude}
              />
            ) : (
              <FilterValueEditor
                field={field}
                operator={row.operator}
                value={row.value}
                onValueChange={(value) => commit({ ...row, value })}
                portalContainer={panelBodyPortal}
              />
            )}
          </Box>
        </Box>
      </Flex>
    </Box>
  );
}

function FilterValueEditor({
  field,
  operator,
  value,
  onValueChange,
  portalContainer,
}: {
  field: FilterSchemaField;
  operator: string;
  value: unknown;
  onValueChange: (v: unknown) => void;
  portalContainer?: HTMLElement | null;
}) {
  const { t } = useTranslation();
  const ft = field.filterType;

  if (ft === 'boolean') {
    const checked = value === true || value === 'true';
    return (
      <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
        <input type="checkbox" checked={checked} onChange={(e) => onValueChange(e.target.checked)} />
        <Text size="2">{t('common.yes')}</Text>
      </label>
    );
  }

  if (ft === 'number') {
    return (
      <FormField label={t('workspace.connectors.filters.value')}>
        {(control) => (
          <input
            {...control}
            type="number"
            value={value === undefined || value === null || value === '' ? '' : String(value)}
            onChange={(e) => {
              const raw = e.target.value;
              if (raw === '') {
                onValueChange(null);
                return;
              }
              const n = parseFloat(raw);
              onValueChange(Number.isNaN(n) ? null : n);
            }}
            style={inputLike}
          />
        )}
      </FormField>
    );
  }

  if (ft === 'datetime') {
    const opLower = operator.toLowerCase();
    if (opLower.startsWith('last_')) {
      return (
        <Text size="2" color="gray" style={{ lineHeight: 1.55 }}>
          {t('workspace.connectors.filters.rollingWindow')}
        </Text>
      );
    }

    const { start, end } = datetimeFilterDisplayPair(operator, value);
    const pickerType = operatorToDateFilterType(operator);
    const startDateProp = pickerType === 'before' ? undefined : start || undefined;
    const endDateProp =
      pickerType === 'before'
        ? end || undefined
        : pickerType === 'between'
          ? end || undefined
          : undefined;

    return (
      <Box style={{ width: '100%', minWidth: 0 }}>
        <DateRangePicker
          label={t('workspace.connectors.filters.selectField', { field: field.displayName })}
          icon="schedule"
          startDate={startDateProp}
          endDate={endDateProp}
          dateType={pickerType}
          fixedDateType={pickerType}
          withTime
          triggerVariant="field"
          summaryBelowTrigger
          portalContainer={portalContainer ?? null}
          defaultDateType={pickerType}
          onApply={(startDate, endDate, dateType) => {
            let startLocal = '';
            let endLocal = '';
            if (dateType === 'after' || dateType === 'on') {
              startLocal = startDate ?? '';
            } else if (dateType === 'before') {
              endLocal = (endDate ?? startDate) ?? '';
            } else if (dateType === 'between') {
              startLocal = startDate ?? '';
              endLocal = endDate ?? '';
            }
            onValueChange(persistDatetimeRangeValue(operator, startLocal, endLocal));
          }}
          onClear={() => {
            onValueChange(persistDatetimeRangeValue(operator, '', ''));
          }}
        />
      </Box>
    );
  }

  return (
    <FormField label={t('workspace.connectors.filters.value')}>
      {(control) => (
        <input
          {...control}
          type="text"
          value={value === undefined || value === null ? '' : String(value)}
          onChange={(e) => onValueChange(e.target.value)}
          style={inputLike}
        />
      )}
    </FormField>
  );
}

function staticOptionsList(field: FilterSchemaField): { id: string; label: string }[] {
  if (!field.options?.length) return [];
  return field.options.map((o) =>
    typeof o === 'string' ? { id: o, label: o } : { id: o.id, label: o.label }
  );
}
