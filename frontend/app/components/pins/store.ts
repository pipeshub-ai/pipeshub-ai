import { create } from 'zustand';
import { captureSession, onSessionEnd } from '@/lib/api/session-cache';
import { PinsApi, type PinKind, type PinnedItem } from './api';

interface PinsState {
  /** Null until the first answer. */
  items: PinnedItem[] | null;
  incomplete: boolean;
  failed: boolean;
  load: () => Promise<void>;
  /** The item was deleted here, or may not be opened any more: it is off the list at once, as it will be in the next answer. */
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

/** The changes of one item that the server has not answered yet. They go to it one after the other, so the last one made here is the last there. */
interface Writes {
  last: Promise<unknown>;
  made: number;
  /** The pin as the server has it, as far as is known here: what shows again when the last change is refused. */
  kept: PinnedItem | undefined;
  /** The item was deleted meanwhile: no answer on its way brings it back. */
  gone: boolean;
}
let writing = new Map<string, Writes>();
/** A list came that may not know of a change made here: another is asked for once all are answered. */
let stale = false;
const keyOf = ({ kind, id }: { kind: PinKind; id: string }) => `${kind}/${id}`;

/** What the person has pinned, once for the rail, All artifacts and the page of an item, so that a change shows in all of them. */
export const usePinsStore = create<PinsState>()((set, get) => ({
  items: null,
  incomplete: false,
  failed: false,

  load: () => {
    const live = captureSession();
    const before = changes;
    if (loading === null) {
      deleted = [];
      // This list is the one that was to be asked for again. When it fails, the next try is the person's.
      stale = false;
    }
    loading ??= PinsApi.list()
      .then(
        ({ items, incomplete }) => {
          if (!live()) return;
          stale = before !== changes || writing.size > 0;
          if (!stale) set({ items: items.filter((item) => !deleted.some(same(item))), incomplete, failed: false });
        },
        () => {
          if (live()) set({ failed: true });
        },
      )
      .finally(() => {
        if (!live()) return;
        loading = null;
        if (stale && writing.size === 0) void get().load();
      });
    return loading;
  },

  forget: (item) => {
    deleted.push(item);
    const writes = writing.get(keyOf(item));
    if (writes) Object.assign(writes, { kept: undefined, gone: true });
    const { items } = get();
    if (items?.some(same(item))) set({ items: items.filter((other) => !same(item)(other)) });
  },

  setPinned: async (item, pinned) => {
    const live = captureSession();
    const others = () => (get().items ?? []).filter((other) => !same(item)(other));
    const key = keyOf(item);
    const earlier = writing.get(key);
    const writes: Writes = earlier ?? { last: Promise.resolve(), made: 0, kept: (get().items ?? []).find(same(item)), gone: false };
    writing.set(key, writes);
    const mine = (writes.made += 1);
    const isLast = () => writes.made === mine;
    changes += 1;
    set({ items: pinned ? [{ pinnedAt: new Date().toISOString(), ...item }, ...others()] : others() });
    const write = async () => {
      if (earlier) await before;
      if (!live()) return;
      try {
        let kept: PinnedItem | undefined;
        if (pinned) kept = await PinsApi.pin(item.kind, item.id);
        else await PinsApi.unpin(item.kind, item.id);
        if (!live()) return;
        writes.kept = writes.gone ? undefined : kept;
        if (kept && isLast()) set({ items: (get().items ?? []).map((other) => (same(item)(other) ? kept : other)) });
      } catch (error) {
        if (live() && isLast()) {
          const back = writes.kept;
          set({ items: back ? [...others(), back].sort((a, b) => Date.parse(b.pinnedAt) - Date.parse(a.pinnedAt)) : others() });
        }
        throw error;
      } finally {
        if (live()) {
          changes += 1;
          if (isLast()) writing.delete(key);
          if (stale && writing.size === 0 && loading === null) void get().load();
        }
      }
    };
    const before = writes.last;
    const written = write();
    writes.last = written.catch(() => undefined);
    await written;
  },
}));

onSessionEnd(() => {
  // An answer to the ended session never comes, so nobody may wait for it. The feature flags end with the session too, and a place
  // on screen asks again once they are back.
  loading = null;
  deleted = [];
  writing = new Map();
  stale = false;
  usePinsStore.setState(usePinsStore.getInitialState(), true);
});
