import { useEffect } from 'react';
import { create } from 'zustand';

/** What an action can need that the workspace has not set up yet, as the server names it. */
export type SetupKind = 'llm' | 'embedding' | 'storage' | 'smtp';

export const SETUP_KINDS: readonly SetupKind[] = ['llm', 'embedding', 'storage', 'smtp'];

/** A chat question kept while its workspace is set up, so it can be asked again. */
export interface HeldQuestion {
  slotId: string;
  question: string;
}

interface SetupRequiredState {
  /** Empty when nothing is waiting on setup. */
  missing: SetupKind[];
  held: HeldQuestion | null;
  /** Mounted chat composers. While one is on screen the card sits above it; otherwise it floats. */
  composers: number;
  /** `held` is kept when the same question is refused again. */
  show: (missing: readonly SetupKind[], held?: HeldQuestion | null) => void;
  dismiss: () => void;
  /** Counts one composer. Returns the unregister function. */
  registerComposer: () => () => void;
}

/**
 * One refusal at a time: the last action refused for missing setup.
 * The card that reads it is the friendly face of the server's guard, not the guard.
 */
export const useSetupRequiredStore = create<SetupRequiredState>((set) => ({
  missing: [],
  held: null,
  composers: 0,
  show: (missing, held) =>
    set((s) => ({ missing: [...missing], held: held === undefined ? s.held : held })),
  dismiss: () => set({ missing: [], held: null }),
  registerComposer: () => {
    set((s) => ({ composers: s.composers + 1 }));
    let registered = true;
    return () => {
      if (!registered) return;
      registered = false;
      set((s) => ({ composers: s.composers - 1 }));
    };
  },
}));

/** Registers the calling chat composer while it is mounted. */
export function useSetupCardComposer(): void {
  const register = useSetupRequiredStore((s) => s.registerComposer);
  useEffect(() => register(), [register]);
}
