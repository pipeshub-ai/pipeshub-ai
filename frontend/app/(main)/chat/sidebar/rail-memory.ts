import { getCurrentUserId } from '@/chat/utils/current-user-id';
import { onSessionEnd } from '@/lib/api/session-cache';

/**
 * What the rail showed last time, per person on this device, so the first paint keeps the same room for it: whether
 * the Projects and Knowledge graph rows showed (1 or 0), whether Shared chats offered to start one (1 or 0, so it stays while empty), how many rows
 * Shared chats showed, its pins and its More included, and how many rows the pinned files and dashboards took. Numbers only, never a title.
 */
export type RailMemory = 'projects' | 'graph' | 'sharedStart' | 'sharedRows' | 'pinnedRows';

/** Older than this, what the rail showed has likely changed, so the first paint goes by nothing rather than by it. */
export const RAIL_MEMORY_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;

const PREFIX = 'pipeshub.rail.';
const keyOf = (name: RailMemory) => `${PREFIX}${getCurrentUserId() ?? 'signed-out'}.${name}`;

/** Whether a person has pinned anything is theirs alone, so it goes with the tab: a session can end while the browser is closed. */
const storageOf = (name: RailMemory): Storage => (name === 'pinnedRows' ? window.sessionStorage : window.localStorage);

/** The value last remembered for the signed-in person; null when there is none, it is stale, or there is no storage. */
export function readRailMemory(name: RailMemory, now = Date.now()): number | null {
  try {
    const stored = storageOf(name).getItem(keyOf(name));
    if (stored === null) return null;
    const { v, at } = JSON.parse(stored) as { v?: unknown; at?: unknown };
    if (typeof v !== 'number' || !Number.isInteger(v) || v < 0 || typeof at !== 'number') return null;
    return now - at > RAIL_MEMORY_MAX_AGE_MS ? null : v;
  } catch {
    return null;
  }
}

export function writeRailMemory(name: RailMemory, value: number): void {
  try {
    storageOf(name).setItem(keyOf(name), JSON.stringify({ v: value, at: Date.now() }));
  } catch {
    // No storage (private mode, quota): the next first paint just has nothing to go by.
  }
}

// Nor may the next person in the same tab read it. Whoever it was, as the session no longer names them here.
onSessionEnd(() => {
  try {
    const { sessionStorage } = window;
    const keys = Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i) ?? '');
    for (const key of keys) if (key.startsWith(PREFIX) && key.endsWith('.pinnedRows')) sessionStorage.removeItem(key);
  } catch {
    // No storage: nothing was kept.
  }
});
