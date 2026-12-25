'use client';

import { create } from 'zustand';
import { devtools } from 'zustand/middleware';
import type { Load } from '../ai-accounts/components/load-state';
import { isHarnessError, toHarnessError } from '../harness-ui/refusal';
import { MemoriesApi, type Memory, type MemoryFilter } from './api';

const failed = (error: unknown) =>
  ({ status: 'error', error: isHarnessError(error) ? error : toHarnessError(error) }) as const;

interface MemoriesState {
  filter: MemoryFilter;
  own: Load<Memory[]>;
  /** What the version a waiting correction would replace says, by id, when the list does not hold it. */
  quotes: Record<string, string>;
  loadOwn: (filter?: MemoryFilter, quiet?: boolean) => Promise<void>;
  /**
   * Rejects with a `HarnessError`; the list is re-read either way, so a refused card shows what changed.
   * `expectedCurrentMemoryId`: a waiting correction's `targetChanged.currentMemoryId`, as its card showed it.
   */
  editOwn: (memoryId: string, content: string, expectedCurrentMemoryId?: string | null) => Promise<void>;
  reviewOwn: (
    memoryId: string,
    decision: 'accepted' | 'rejected',
    expectedCurrentMemoryId?: string | null,
  ) => Promise<void>;
  removeOwn: (memoryId: string) => Promise<void>;
  /** Whether the person's runs use and keep memories. */
  remember: Load<boolean>;
  loadRemember: () => Promise<void>;
  /** Rejects with a `HarnessError`; the switch keeps what the server last said. */
  setRemember: (remember: boolean) => Promise<void>;
  reset: () => void;
}

const initial = {
  filter: 'all' as MemoryFilter,
  own: { status: 'loading' } as Load<Memory[]>,
  quotes: {} as Record<string, string>,
  remember: { status: 'loading' } as Load<boolean>,
};

/** Bumped by each list load; an older load's answer, arriving after a newer one began, is dropped. */
let loads = 0;
/** The newest list load. A superseded one settles only with it, so its caller reads the list that load leaves. */
let latest: Promise<void> = Promise.resolve();

export const useMemoriesStore = create<MemoriesState>()(
  devtools(
    (set, get) => {
      const readOwn = async (load: number, filter: MemoryFilter, quiet: boolean): Promise<void> => {
        set({ filter, ...(quiet ? {} : { own: { status: 'loading' } }) });
        let data: Memory[];
        try {
          data = await MemoriesApi.listOwn(filter);
          if (load !== loads) return;
          // An earlier load's quotes may be of a version edited since; until this load reads them, none is shown.
          set({ own: { status: 'ready', data }, quotes: {} });
        } catch (error) {
          if (load === loads) set({ own: failed(error) });
          return;
        }
        // "Waiting for review" does not list the accepted version a correction would replace: read it to quote it.
        const listed = new Set(data.map((m) => m.memoryId));
        const heads = [
          ...new Set(data.flatMap((m) => m.targetChanged?.currentMemoryId ?? [])),
        ].filter((id) => !listed.has(id));
        // An unreadable version is shown without its words.
        const read = await Promise.all(heads.map((id) => MemoriesApi.get(id).catch(() => null)));
        if (load !== loads) return;
        set({ quotes: Object.fromEntries(read.flatMap((m) => (m ? [[m.memoryId, m.content]] : []))) });
      };

      return {
        ...initial,

        loadOwn: async (filter = get().filter, quiet = false) => {
          const run = readOwn(++loads, filter, quiet);
          latest = run;
          let settled = run;
          await settled;
          while (latest !== settled) {
            settled = latest;
            await settled;
          }
        },

        editOwn: async (memoryId, content, expectedCurrentMemoryId) => {
          try {
            await MemoriesApi.edit(memoryId, content, expectedCurrentMemoryId);
          } finally {
            await get().loadOwn(undefined, true);
          }
        },

        reviewOwn: async (memoryId, decision, expectedCurrentMemoryId) => {
          try {
            await MemoriesApi.review(memoryId, decision, expectedCurrentMemoryId);
          } finally {
            await get().loadOwn(undefined, true);
          }
        },

        removeOwn: async (memoryId) => {
          await MemoriesApi.remove(memoryId);
          await get().loadOwn(undefined, true);
        },

        loadRemember: async () => {
          try {
            set({ remember: { status: 'ready', data: await MemoriesApi.remember() } });
          } catch (error) {
            set({ remember: failed(error) });
          }
        },

        setRemember: async (remember) => {
          set({ remember: { status: 'ready', data: await MemoriesApi.setRemember(remember) } });
        },

        reset: () => set(initial),
      };
    },
    { name: 'agent-memories' },
  ),
);
