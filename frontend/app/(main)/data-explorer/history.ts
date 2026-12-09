import type { SearchFilter } from './types';

export interface HistoryEntry {
  collection: string;
  filter?: SearchFilter;
}

const KEY = 'pipeshub.dataExplorer.history';
const MAX = 15;

// Per tab only (sessionStorage): a search value can be a person's email or a record name, so it does not outlive the tab.
function store(): Storage | null {
  try {
    return typeof window === 'undefined' ? null : window.sessionStorage;
  } catch {
    return null;
  }
}

const same = (a: HistoryEntry, b: HistoryEntry) =>
  a.collection === b.collection && JSON.stringify(a.filter ?? null) === JSON.stringify(b.filter ?? null);

export function loadHistory(): HistoryEntry[] {
  try {
    const raw = store()?.getItem(KEY);
    const parsed = raw ? (JSON.parse(raw) as unknown) : [];
    return Array.isArray(parsed) ? (parsed as HistoryEntry[]).filter((h) => typeof h?.collection === 'string').slice(0, MAX) : [];
  } catch {
    return [];
  }
}

export function pushHistory(entry: HistoryEntry): HistoryEntry[] {
  const next = [entry, ...loadHistory().filter((h) => !same(h, entry))].slice(0, MAX);
  try {
    store()?.setItem(KEY, JSON.stringify(next));
  } catch {
    // A full or blocked storage only loses the history.
  }
  return next;
}

export function clearHistory(): void {
  try {
    store()?.removeItem(KEY);
  } catch {
    // nothing kept
  }
}
