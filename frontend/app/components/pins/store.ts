import { create } from 'zustand';
import { captureSession, onSessionEnd } from '@/lib/api/session-cache';
import { PinsApi, type PinKind, type PinnedItem } from './api';

interface PinsState {
  /** Null until the first answer. */
  items: PinnedItem[] | null;
  incomplete: boolean;
  failed: boolean;
  load: () => Promise<void>;
  /** The item was deleted here: it is off the list at once, as it will be in the next answer. */
  forget: (item: Pick<PinnedItem, 'kind' | 'id'>) => void;
  /** Shows the change at once, and takes it back when the server refuses it; then rejects with the server's error. */
  setPinned: (item: Pick<PinnedItem, 'kind' | 'id' | 'title'> & Partial<PinnedItem>, pinned: boolean) => Promise<void>;
}

const same = (a: { kind: PinKind; id: string }) => (b: { kind: PinKind; id: string }) => a.kind === b.kind && a.id === b.id;

/** Goes up with every change made here: a list asked for before a change does not undo it when it arrives. */
let changes = 0;
/** Deleted since the list that is on its way was asked for, which may still hold them. */
let deleted: Pick<PinnedItem, 'kind' | 'id'>[] = [];
let loading: Promise<void> | null = null;

/** What the person has pinned, once for the rail, All artifacts and the page of an item, so that a change shows in all of them. */
export const usePinsStore = create<PinsState>()((set, get) => ({
  items: null,
  incomplete: false,
  failed: false,

  load: () => {
    const live = captureSession();
    const before = changes;
    if (loading === null) deleted = [];
    loading ??= PinsApi.list()
      .then(
        ({ items, incomplete }) => {
          if (live() && before === changes) set({ items: items.filter((item) => !deleted.some(same(item))), incomplete, failed: false });
        },
        () => {
          if (live()) set({ failed: true });
        },
      )
      .finally(() => {
        if (live()) loading = null;
      });
    return loading;
  },

  forget: (item) => {
    deleted.push(item);
    const { items } = get();
    if (items?.some(same(item))) set({ items: items.filter((other) => !same(item)(other)) });
  },

  setPinned: async (item, pinned) => {
    const live = captureSession();
    const others = () => (get().items ?? []).filter((other) => !same(item)(other));
    const before = (get().items ?? []).find(same(item));
    changes += 1;
    set({ items: pinned ? [{ pinnedAt: new Date().toISOString(), ...item }, ...others()] : others() });
    try {
      if (pinned) {
        const made = await PinsApi.pin(item.kind, item.id);
        if (live()) set({ items: (get().items ?? []).map((other) => (same(item)(other) ? made : other)) });
      } else {
        await PinsApi.unpin(item.kind, item.id);
      }
    } catch (error) {
      if (live()) {
        const back = before ? [...others(), before].sort((a, b) => Date.parse(b.pinnedAt) - Date.parse(a.pinnedAt)) : others();
        set({ items: back });
      }
      throw error;
    } finally {
      changes += 1;
    }
  },
}));

onSessionEnd(() => {
  // An answer to the ended session never comes, so nobody may wait for it. The feature flags end with the session too, and a place
  // on screen asks again once they are back.
  loading = null;
  deleted = [];
  usePinsStore.setState(usePinsStore.getInitialState(), true);
});
