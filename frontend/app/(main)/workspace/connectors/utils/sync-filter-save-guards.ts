/**
 * Legacy parity (see legacy connector-config-form): when saving filters/sync settings,
 * prompt before API save if manual indexing is on or no meaningful sync filters are set.
 */
import type { FilterSchemaField } from '../types';

type FilterRow = { operator?: string; value?: unknown };

function isFilterRow(raw: unknown): raw is FilterRow {
  return (
    typeof raw === 'object' &&
    raw !== null &&
    !Array.isArray(raw) &&
    'operator' in raw &&
    typeof (raw as FilterRow).operator === 'string'
  );
}

function isListLikeFilterField(field: FilterSchemaField): boolean {
  if (field.fieldType === 'MULTISELECT' || field.fieldType === 'TAGS') return true;
  const ft = String(field.filterType ?? '').toLowerCase();
  return ft === 'list' || ft === 'multiselect' || ft === 'select';
}

/**
 * Whether a filter row counts as configured (UI active state, summary chips, save guards).
 * Must stay aligned with default seeding in filters-section.tsx.
 */
export function isMeaningfulFilterRow(field: FilterSchemaField, raw: unknown): boolean {
  if (raw === undefined || raw === null) return false;
  if (!isFilterRow(raw) || !raw.operator?.trim()) return false;
  const operator = raw.operator.trim();
  const { value } = raw;
  const ft = String(field.filterType ?? '').toLowerCase();
  if (ft === 'list' || ft === 'multiselect' || isListLikeFilterField(field)) {
    if (Array.isArray(value)) {
      if (value.length > 0 || field.defaultOperator) {
        return true;
      }
    }
    return false;
  }
  if (ft === 'boolean') {
    return value === true || value === false;
  }
  if (ft === 'datetime') {
    const op = operator.toLowerCase();
    if (op.startsWith('last_')) return true;
    const v = value as { start?: unknown; end?: unknown } | null;
    if (!v || typeof v !== 'object' || Array.isArray(v)) return false;
    const startOk =
      v.start !== undefined &&
      v.start !== null &&
      v.start !== '' &&
      !(typeof v.start === 'number' && (v.start <= 0 || Number.isNaN(v.start)));
    const endOk =
      v.end !== undefined &&
      v.end !== null &&
      v.end !== '' &&
      !(typeof v.end === 'number' && (v.end <= 0 || Number.isNaN(v.end)));
    return startOk || endOk;
  }
  if (value === '' || value === undefined || value === null) return false;
  if (typeof value === 'string' && !value.trim()) return false;
  return true;
}

/**
 * True when at least one sync-schema filter has a meaningful value (indexing filters excluded).
 */
export function hasAnySyncFiltersSelected(
  syncFields: FilterSchemaField[] | undefined,
  syncFormValues: Record<string, unknown>
): boolean {
  if (!syncFields?.length) return false;
  return syncFields.some((field) => isMeaningfulFilterRow(field, syncFormValues[field.name]));
}

/** The ids a list or string filter row holds. */
function rowValues(raw: unknown): string[] {
  const rawValue = isFilterRow(raw) ? raw.value : undefined;
  const items: unknown[] = Array.isArray(rawValue) ? rawValue : typeof rawValue === 'string' ? [rawValue] : [];
  return items
    .map((item) => (item && typeof item === 'object' && 'id' in item ? (item as { id: unknown }).id : item))
    .filter((id): id is string => typeof id === 'string' && id.trim().length > 0);
}

/** The code connectors' repository selection (GitHub, GitLab): a Branch applies only while it holds one repository. */
const REPO_SELECTION_FIELDS = ['repo_ids', 'project_ids'];

/**
 * Save-time rule mirrored from the backend registry (`sync_filter_selection_problems`):
 * a required sync filter needs a value, a `select` filter takes exactly one, and a
 * multiselect with `maxSelections` takes at most that many, by `in` only.
 * Wording matches the API's 400 detail so the user sees one message either way.
 */
export function syncFilterRowError(field: FilterSchemaField, raw: unknown): string | null {
  const ft = String(field.filterType ?? '').toLowerCase();
  const values = rowValues(raw);
  const cap = field.maxSelections;
  const capped = ft === 'multiselect' && typeof cap === 'number';
  // `values` only reads list and string rows, so non-list required fields cannot be judged here.
  if (field.required && isListLikeFilterField(field) && values.length === 0) {
    if (ft !== 'select') {
      return `Select at least one entry in ${field.displayName} before saving.`;
    }
    return (
      `Select a ${field.displayName.toLowerCase()} before saving. ` +
      `Each connector instance syncs exactly one ${field.displayName.toLowerCase()}.`
    );
  }
  if (ft === 'select' && values.length > 1) {
    return (
      `${field.displayName} has ${values.length} selections. Narrow it down to one to ` +
      `continue, as each connector instance syncs exactly one ${field.displayName.toLowerCase()}.`
    );
  }
  if (capped && values.length > cap) {
    return (
      `${field.displayName} has ${values.length} selections; one connector instance syncs at most ${cap}. ` +
      `Remove ${values.length - cap}, or add another connector instance for the rest.`
    );
  }
  if ((ft === 'select' || capped) && values.length > 0) {
    const operator = isFilterRow(raw) ? String(raw.operator ?? '').trim().toLowerCase() : '';
    if (operator !== 'in') {
      return (
        `Re-select the ${field.displayName.toLowerCase()} to continue. The saved ` +
        `configuration uses an unsupported '${operator}' rule.`
      );
    }
  }
  return null;
}

export function collectSyncFilterErrors(
  syncFields: FilterSchemaField[] | undefined,
  syncFormValues: Record<string, unknown>
): Record<string, string> {
  const errors: Record<string, string> = {};
  for (const field of syncFields ?? []) {
    const message = syncFilterRowError(field, syncFormValues[field.name]);
    if (message) errors[field.name] = message;
  }
  const repos = Math.max(0, ...REPO_SELECTION_FIELDS.map((name) => rowValues(syncFormValues[name]).length));
  if (repos > 1 && rowValues(syncFormValues.branch).length > 0 && !errors.branch) {
    errors.branch =
      `Branch applies only when one repository is selected (${repos} are). Clear Branch to sync each ` +
      "repository's default branch, or pin a revision per repository in Pinned Revisions.";
  }
  return errors;
}

/** Manual indexing toggle lives under indexing filters as `enable_manual_sync`. */
export function isManualIndexingEnabled(indexingFormValues: Record<string, unknown>): boolean {
  const raw = indexingFormValues.enable_manual_sync as FilterRow | { value?: unknown } | undefined;
  if (raw === undefined || raw === null) return false;
  if (typeof raw === 'object' && 'value' in raw) {
    return raw.value === true || raw.value === 'true';
  }
  return false;
}
