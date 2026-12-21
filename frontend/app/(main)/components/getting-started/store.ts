'use client';

import { create } from 'zustand';
import { resetStoreOnSessionEnd } from '@/lib/api/session-cache';

export type GuideId =
  | 'ask'
  | 'connector'
  | 'askConnector'
  | 'skill'
  | 'createProject'
  | 'instructions'
  | 'askProject'
  | 'upload'
  | 'collection'
  | 'askCollection'
  | 'createAgent'
  | 'callAgent'
  | 'createSchedule'
  | 'runSchedule';

/** `on` is false for someone who had chats before this card existed, or who put it away. */
export interface Progress {
  on: boolean;
  done: string[];
  /** Goal pages the card has already opened on by itself. */
  visited?: string[];
}

const key = (userId: string) => `pipeshub:getting-started:${userId}`;

const read = (userId: string): Progress | null => {
  try {
    const stored = JSON.parse(window.localStorage.getItem(key(userId)) ?? 'null') as Progress | null;
    // Anything else here is read as "not decided yet", so it is asked again rather than broken on.
    const strings = (list: unknown) => Array.isArray(list) && list.every((item) => typeof item === 'string');
    return typeof stored?.on === 'boolean' && strings(stored.done) && (stored.visited === undefined || strings(stored.visited))
      ? stored
      : null;
  } catch {
    return null;
  }
};

interface State {
  userId: string | null;
  /** Null until this browser has decided whether the person gets the card. */
  progress: Progress | null;
  /** A built-in `GuideId`, or the guide of a step an edition adds. */
  guide: string | null;
  /** The step that ticked last, until the card has shown it: a tick can happen where the rail has no card. */
  fresh: string | null;
  /** Steps done before the card was decided: applied if the person gets it. */
  early: string[];
  seen: () => void;
  hydrate: (userId: string) => void;
  save: (progress: Progress) => void;
  mark: (...steps: string[]) => void;
  setGuide: (guide: string | null) => void;
}

export const useGettingStartedStore = create<State>()((set, get) => ({
  userId: null,
  progress: null,
  guide: null,
  fresh: null,
  early: [],
  seen: () => set({ fresh: null }),
  hydrate: (userId) => {
    // What is in memory is newer than storage when a write failed.
    if (get().userId === userId && get().progress) return;
    const progress = read(userId);
    set({ userId, progress });
    const { early, mark } = get();
    if (progress && early.length > 0) {
      set({ early: [] });
      mark(...early);
    }
  },
  save: (progress) => {
    const { userId } = get();
    if (!userId) return;
    try {
      window.localStorage.setItem(key(userId), JSON.stringify(progress));
    } catch {
      // Private mode: the ticks last this page only.
    }
    const { early, mark } = get();
    set({ progress, early: [] });
    if (early.length > 0) mark(...early);
  },
  mark: (...steps) => {
    const { progress, save, guide } = get();
    if (!progress) set((s) => ({ early: [...s.early, ...steps] }));
    if (!progress?.on) return;
    // Doing what a bubble is about ends it, also when the step is being done a second time.
    const redone =
      guide === 'instructions' &&
      progress.done.includes('instructions') &&
      steps.some((id) => id.startsWith('projectInstructions:'));
    if (guide && (steps.includes(guide) || redone)) set({ guide: null });
    const fresh = steps.filter((step) => !progress.done.includes(step));
    if (fresh.length === 0) return;
    const done = [...progress.done, ...fresh];
    // "Add files and instructions" is one step with two halves, both in one project.
    const both = done.some(
      (id) => id.startsWith('projectFiles:') && done.includes(`projectInstructions:${id.slice(13)}`),
    );
    if (both && !done.includes('instructions')) {
      fresh.push('instructions');
      done.push('instructions');
    }
    save({ ...progress, done });
    const shown = fresh.filter((id) => !id.includes(':'));
    if (guide && shown.includes(guide)) set({ guide: null });
    if (shown.length > 0) set({ fresh: shown[shown.length - 1] });
  },
  setGuide: (guide) => set({ guide }),
}));

resetStoreOnSessionEnd(useGettingStartedStore);

type Picked = { connector: string; mentioned?: boolean };

/** Ticks what an accepted question shows the person has done. */
export function recordAsk(
  applied?: {
    apps?: readonly Picked[];
    kb?: readonly Picked[];
    recordGroups?: readonly Picked[];
  },
  scope: { projectId?: string | null; agentId?: string | null; skill?: boolean } = {},
) {
  const steps = ['ask'];
  if (scope.projectId) steps.push('askProject');
  if (scope.agentId) steps.push('callAgent');
  const all = [...(applied?.apps ?? []), ...(applied?.kb ?? []), ...(applied?.recordGroups ?? [])];
  // A project or an agent brings its own sources; there only an @ is the person's pick.
  const picked = scope.projectId || scope.agentId ? all.filter((node) => node.mentioned) : all;
  if (picked.some((node) => node.connector === 'KB')) steps.push('askCollection');
  if (picked.some((node) => node.connector && node.connector !== 'KB')) steps.push('askConnector');
  if (scope.skill) steps.push('skill');
  useGettingStartedStore.getState().mark(...steps);
}

/** A step's real action succeeded. Does nothing for someone without the card. */
export const recordStep = (step: string) => useGettingStartedStore.getState().mark(step);
