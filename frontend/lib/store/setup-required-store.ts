import { useEffect } from 'react';
import { create } from 'zustand';
import { onSessionEnd } from '@/lib/api/session-cache';
import type { AttachmentRef, TurnOptions } from '@/app/(main)/chat/types';

/** What an action can need that the workspace has not set up yet, as the server names it. */
export type SetupKind = 'llm' | 'embedding' | 'storage' | 'smtp';

/** What can be set up in a panel over the current page. */
export type SetupPanelKind = SetupKind | 'invite';

export const SETUP_KINDS: readonly SetupKind[] = ['llm', 'embedding', 'storage', 'smtp'];

/** A chat question kept while its workspace is set up, so it can be asked again. */
export interface HeldQuestion {
  slotId: string;
  question: string;
  attachments?: AttachmentRef[];
  /** Sources the question names with `@`: they scope it when it is asked again. */
  mentionIds?: string[];
  /** What was chosen for that one message (a dry run among them): it must not go out again without it. */
  turn?: TurnOptions;
}

interface SetupRequiredState {
  /** Empty when nothing is waiting on setup. */
  missing: SetupKind[];
  /** Kinds in `missing` that this person cannot set, admin or not. */
  locked: SetupKind[];
  held: HeldQuestion | null;
  /** What the held question was refused for and is not yet saved: a later refusal elsewhere must not lose it. */
  heldNeeds: SetupKind[];
  /** The last refusal was the held question itself, so its card belongs to that chat, not to other pages. */
  fromChat: boolean;
  /** Mounted chat composers. While one is on screen the card sits above it; otherwise it floats. */
  composers: number;
  /** The setup panel that is open, if any. */
  panel: SetupPanelKind | null;
  openPanel: (panel: SetupPanelKind | null) => void;
  /** `held` is kept when the same question is refused again. */
  show: (missing: readonly SetupKind[], held?: HeldQuestion | null, locked?: readonly SetupKind[]) => void;
  dismiss: () => void;
  /** A settings save set these up. A held question keeps the card, to be asked from there. */
  resolve: (kinds: readonly SetupKind[]) => void;
  /** Counts one composer. Returns the unregister function. */
  registerComposer: () => () => void;
}

/**
 * One refusal at a time: the last action refused for missing setup.
 * The card that reads it is the friendly face of the server's guard, not the guard.
 */
export const useSetupRequiredStore = create<SetupRequiredState>((set) => ({
  missing: [],
  locked: [],
  held: null,
  heldNeeds: [],
  fromChat: false,
  composers: 0,
  panel: null,
  openPanel: (panel) => set({ panel }),
  show: (missing, held, locked = []) =>
    set((s) => ({
      missing: [...missing],
      // A lock on something the held question still waits for outlives a later refusal too.
      locked: held === undefined ? [...new Set([...s.locked.filter((k) => s.heldNeeds.includes(k)), ...locked])] : [...locked],
      held: held === undefined ? s.held : held,
      heldNeeds: held === undefined ? s.heldNeeds : held ? [...missing] : [],
      fromChat: Boolean(held),
    })),
  dismiss: () => set({ missing: [], locked: [], held: null, heldNeeds: [], fromChat: false }),
  resolve: (kinds) =>
    set((s) => ({
      missing: s.missing.filter((k) => !kinds.includes(k)),
      heldNeeds: s.heldNeeds.filter((k) => !kinds.includes(k)),
    })),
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

// A held question and its files are the signed-in person's: the next one on this browser must not see them.
onSessionEnd(() => {
  useSetupRequiredStore.getState().dismiss();
  useSetupRequiredStore.getState().openPanel(null);
});

/** Registers the calling chat composer while it is mounted. */
export function useSetupCardComposer(): void {
  const register = useSetupRequiredStore((s) => s.registerComposer);
  useEffect(() => register(), [register]);
}
