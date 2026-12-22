import { create } from 'zustand';
import type { RegistryToolsetRow } from '@/app/(main)/toolsets/api';

interface ActionsState {
  createFor: RegistryToolsetRow | null;
  /** The setup form was opened from "Replace stored settings": every secret is required and the save says so. */
  replaceUnreadable: boolean;
  postCreateNoticeOpen: boolean;
  openSetupPanel: (row: RegistryToolsetRow, options?: { replaceUnreadable?: boolean }) => void;
  closeSetupPanel: () => void;
  setPostCreateNoticeOpen: (open: boolean) => void;
  reset: () => void;
}

export const useActionsStore = create<ActionsState>()((set) => ({
  createFor: null,
  replaceUnreadable: false,
  postCreateNoticeOpen: false,
  openSetupPanel: (row, options) => set({ createFor: row, replaceUnreadable: options?.replaceUnreadable === true }),
  closeSetupPanel: () => set({ createFor: null, replaceUnreadable: false }),
  setPostCreateNoticeOpen: (open) => set({ postCreateNoticeOpen: open }),
  reset: () => set({ createFor: null, replaceUnreadable: false, postCreateNoticeOpen: false }),
}));
