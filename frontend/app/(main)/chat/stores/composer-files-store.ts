import { useCallback, type Dispatch, type SetStateAction } from 'react';
import { create } from 'zustand';
import { onSessionEnd } from '@/lib/api/session-cache';
import { useChatStore } from '@/chat/store';
import type { ChatSlot, UploadedFile } from '@/chat/types';
import { newChatKeyFor } from './composer-filters-store';

/**
 * The files picked for each chat's unsent message, by the box they are in (`openBoxKey`): they wait there with its text
 * while another chat is open, uploads going on, and no other box shows or sends them. In memory only, so a reload drops
 * them.
 */
const useComposerFilesStore = create<Record<string, UploadedFile[]>>(() => ({}));

const NONE: UploadedFile[] = [];

/** The uploads under way, by file id. */
const uploads = new Map<string, AbortController>();
/** What an upload came to while its file was in no box: an extension hands files from one box to another. */
const endedMeanwhile = new Map<string, Partial<UploadedFile>>();

type ChatState = Pick<ReturnType<typeof useChatStore.getState>, 'activeSlotId' | 'slots'>;

const started = (slot: ChatSlot): boolean => slot.messages.length > 0 || slot.isStreaming;

/** The box of a new chat: one for each agent, one for all others, projects too, as its text is kept (`buildDraftKey`). */
const newChatKey = (agentId: string | null | undefined): string => newChatKeyFor({ agentId });

/** The box of the open chat: by its id, by its slot until the server names it, or a new chat's. */
export function openBoxKey(state: ChatState, agentId: string | null | undefined): string {
  const slotId = state.activeSlotId;
  const slot = slotId ? state.slots[slotId] : undefined;
  if (slotId && slot && (slot.convId || started(slot))) return slot.convId || slotId;
  return newChatKey(agentId);
}

export const filesIn = (key: string): UploadedFile[] => useComposerFilesStore.getState()[key] ?? NONE;

export function setFilesIn(key: string, next: SetStateAction<UploadedFile[]>): void {
  const before = filesIn(key);
  const files = (typeof next === 'function' ? next(before) : next).map((file) => {
    const ended = endedMeanwhile.get(file.id);
    endedMeanwhile.delete(file.id);
    return ended ? { ...file, ...ended } : file;
  });
  if (files.length === 0 && before.length === 0) return;
  const { [key]: _before, ...others } = useComposerFilesStore.getState();
  useComposerFilesStore.setState(files.length > 0 ? { ...others, [key]: files } : others, true);
}

function moveFiles(from: string, to: string): void {
  const files = filesIn(from);
  if (files.length === 0) return;
  setFilesIn(from, []);
  setFilesIn(to, (held) => [...held, ...files]);
}

/** The files of one box, and a way to change them there, whichever chat is open by then. */
export function useComposerFiles(key: string): [UploadedFile[], Dispatch<SetStateAction<UploadedFile[]>>] {
  const files = useComposerFilesStore((boxes) => boxes[key] ?? NONE);
  const setFiles = useCallback((next: SetStateAction<UploadedFile[]>) => setFilesIn(key, next), [key]);
  return [files, setFiles];
}

/** Starts (or starts again) the upload of `fileId`; the signal stops it. */
export function beginUpload(fileId: string): AbortSignal {
  stopUpload(fileId);
  const controller = new AbortController();
  uploads.set(fileId, controller);
  updateFile(fileId, { status: 'uploading', errorMessage: undefined });
  return controller.signal;
}

/** What the upload came to, on the file in whichever box holds it. */
export function endUpload(fileId: string, outcome: Partial<UploadedFile>): void {
  uploads.delete(fileId);
  if (!updateFile(fileId, outcome)) endedMeanwhile.set(fileId, outcome);
}

export function stopUpload(fileId: string): void {
  uploads.get(fileId)?.abort();
  uploads.delete(fileId);
}

function updateFile(fileId: string, patch: Partial<UploadedFile>): boolean {
  const boxes = useComposerFilesStore.getState();
  const key = Object.keys(boxes).find((k) => boxes[k].some((file) => file.id === fileId));
  if (key === undefined) return false;
  setFilesIn(key, (files) => files.map((file) => (file.id === fileId ? { ...file, ...patch } : file)));
  return true;
}

// The first message of a new chat gives it a box of its own, and the server then its id: what waits in the box goes along,
// open or not, and back when that message is refused and taken out again. Only the open chat starts from the new chat's
// box; a slot started beside it (a compared model) does not.
useChatStore.subscribe((state, prev) => {
  if (state.slots === prev.slots) return;
  for (const [slotId, slot] of Object.entries(state.slots)) {
    const was = prev.slots[slotId];
    if (!was || was === slot || was.convId) continue;
    if (slotId === state.activeSlotId && started(slot) && !started(was)) moveFiles(newChatKey(slot.threadAgentId), slotId);
    if (slot.convId) moveFiles(slotId, slot.convId);
    else if (started(was) && !started(slot)) moveFiles(slotId, newChatKey(slot.threadAgentId));
  }
});

// Electron signs out without a page load: one person's files must never reach the next person.
onSessionEnd(() => {
  for (const controller of uploads.values()) controller.abort();
  uploads.clear();
  endedMeanwhile.clear();
  useComposerFilesStore.setState({}, true);
});
