'use client';

import { useEffect, useSyncExternalStore } from 'react';
import useSWR from 'swr';
import { isSwrReadUnavailable, SWR_POLICY, writeSwrKey } from '@/lib/api/swr-cache';
import { isGoneError } from '@/lib/api/api-error';
import { captureSession, onSessionEnd } from '@/lib/api/session-cache';
import { ProjectApi, projectDetailKey } from '@/chat/project-api';
import { detailWritesOf } from '@/chat/project-detail-writes';
import type { ProjectDetail } from '@/chat/project-types';
import { currentOpenSeq, useChatOpen } from '@/chat/chat-open';

export { continueOpenAsChat, expectAddress, openAgainIfShown, useChatOpen, useOpenEndsOnLeave } from '@/chat/chat-open';

export interface ProjectDetailState {
  /** The project to show; null while loading or when it cannot be shown. */
  project: ProjectDetail | null;
  /** Nothing to show: it failed before loading, or the project is gone. */
  unavailable: boolean;
  /** Deleted, left, or not this user's to open (403/404). */
  gone: boolean;
}

type Answer = { kind: 'ok'; detail: ProjectDetail } | { kind: 'refused' | 'failed'; error: unknown };

/** One `GET /projects/:id`, numbered in the order it was asked, and the open it was asked in. */
interface ProjectRead {
  n: number;
  open: number;
  projectId: string;
  /** This tab's own writes of the cached detail when it was asked (`noteDetailWrite`). */
  writes: number;
  promise: Promise<ProjectDetail>;
  answer?: Answer;
}

let readsAsked = 0;
/** Per project: the reads still out. */
const outstanding = new Map<string, ProjectRead[]>();
/** Per project: the answer that holds, the newest one asked that has answered (see `settle`). */
const decided = new Map<string, ProjectRead>();
/**
 * Per project: the newest read, while it is out and for the dedupe window after a success, so another screen's reader
 * of the project mounting meanwhile waits for it instead of asking again. A failure is never shared.
 */
const shared = new Map<string, ProjectRead>();
const readListeners = new Set<() => void>();
let readsVersion = 0;

function readsChanged(): void {
  readsVersion += 1;
  readListeners.forEach((listener) => listener());
}

function subscribeReads(listener: () => void): () => void {
  readListeners.add(listener);
  return () => {
    readListeners.delete(listener);
  };
}

onSessionEnd(() => {
  outstanding.clear();
  decided.clear();
  shared.clear();
  readsChanged();
});

/**
 * Takes `read`'s answer as the one that holds, unless it is already out of date:
 * - a newer read of the project is out (it was asked after this one: wait for it), or one has answered;
 * - it is a failure (a 500, no network), and this open was already told yes or no: a failure does not take that back.
 */
function settle(read: ProjectRead, answer: Answer): void {
  read.answer = answer;
  const left = (outstanding.get(read.projectId) ?? []).filter((r) => r !== read);
  if (left.length) outstanding.set(read.projectId, left);
  else outstanding.delete(read.projectId);
  if (answer.kind !== 'ok') {
    if (shared.get(read.projectId) === read) shared.delete(read.projectId);
  } else {
    setTimeout(() => {
      if (shared.get(read.projectId) === read) shared.delete(read.projectId);
    }, SWR_POLICY.list60s.dedupingInterval);
  }
  const held = decided.get(read.projectId);
  const outOfDate =
    left.some((r) => r.n > read.n) ||
    (held !== undefined && held.n > read.n) ||
    (answer.kind === 'failed' && held?.open === read.open && held.answer?.kind !== 'failed');
  if (!outOfDate) {
    decided.set(read.projectId, read);
    // A save, delete or leave in this tab since it was asked is newer than this answer.
    if (answer.kind === 'ok' && detailWritesOf(read.projectId) === read.writes) {
      writeSwrKey(projectDetailKey(read.projectId), answer.detail);
    }
  }
  readsChanged();
}

/** Asks for the project now, in the current open. Callers show their own error, so the client's toast is suppressed. */
function readProject(projectId: string): ProjectRead {
  readsAsked += 1;
  const read: ProjectRead = {
    n: readsAsked,
    open: currentOpenSeq(),
    projectId,
    writes: detailWritesOf(projectId),
    promise: ProjectApi.get(projectId, { suppressErrorToast: true }),
  };
  outstanding.set(projectId, [...(outstanding.get(projectId) ?? []), read]);
  shared.set(projectId, read);
  // Signed out, or someone else signed in, while it was out: the answer is not theirs.
  const sameSession = captureSession();
  read.promise.then(
    (detail) => {
      if (sameSession()) settle(read, { kind: 'ok', detail });
    },
    (error: unknown) => {
      if (sameSession()) settle(read, { kind: isGoneError(error) ? 'refused' : 'failed', error });
    },
  );
  return read;
}

/** What open `seq` was told about the project: undefined while nothing asked in it has answered. */
function answerIn(seq: number, projectId: string): Answer | undefined {
  const held = decided.get(projectId);
  return held && held.open === seq ? held.answer : undefined;
}

function askedIn(seq: number, projectId: string): boolean {
  return (outstanding.get(projectId) ?? []).some((r) => r.open === seq);
}

/**
 * A project's detail, read for the open on screen (`useChatOpen`): the chat page, its rail and its header read it here,
 * one request per open, shared by all of them.
 *
 * Only an answer asked in this open counts: one an earlier open got, a success or a refusal, says nothing (the person
 * may have been added or removed since), so every open asks once. Of the answers asked in it, the newest asked holds
 * (`settle`). A project deleted or left in this tab (`null` in the shared entry) is never asked for again. The shared
 * entry is the one the project's own screens write: its latest copy is shown once this open was told yes, and a
 * refresh of it is a new read in this open.
 *
 * `ask: false` only reads what this open was told, for a screen that shows the project of the chat on screen but is
 * not the one that decides whether to ask (a header can still name the last chat's project as the address changes).
 */
export function useOpenProjectDetail(projectId: string | null, { ask = true }: { ask?: boolean } = {}): ProjectDetailState {
  const open = useChatOpen();
  useSyncExternalStore(subscribeReads, () => readsVersion, () => 0);
  // Never read on mount: this open asks for itself (below). A refresh or revalidation of the entry reads again.
  const entry = useSWR<ProjectDetail | null>(
    projectId ? projectDetailKey(projectId) : null,
    ([, id]: ReturnType<typeof projectDetailKey>) => readProject(id).promise,
    {
      ...SWR_POLICY.list60s,
      revalidateOnMount: false,
      revalidateIfStale: false,
      revalidateOnReconnect: false,
    },
  );
  const goneHere = Boolean(projectId) && entry.data === null;
  const asking = ask && projectId !== null && !goneHere && open.seq > 0;
  useEffect(() => {
    if (!asking || !projectId || currentOpenSeq() !== open.seq) return;
    if (answerIn(open.seq, projectId) || askedIn(open.seq, projectId)) return;
    readProject(projectId);
  }, [asking, projectId, open.seq]);

  if (!projectId) return { project: null, unavailable: false, gone: false };
  if (goneHere) return { project: null, unavailable: true, gone: true };
  const answer = answerIn(open.seq, projectId);
  if (answer?.kind === 'ok') return { project: entry.data ?? answer.detail, unavailable: false, gone: false };
  if (answer) return { project: null, unavailable: true, gone: answer.kind === 'refused' };
  return { project: null, unavailable: false, gone: false };
}

/**
 * One project's detail for a screen outside the chat page's opens (the Projects page, a settings dialog): the shared,
 * cached read, one request for every reader of the same id. A reader mounting while the chat page's read of the
 * project is out, or within the dedupe window after it answered yes, uses that answer.
 */
export function useProjectDetail(projectId: string | null): ProjectDetailState {
  useSyncExternalStore(subscribeReads, () => readsVersion, () => 0);
  const recent = projectId ? shared.get(projectId) : undefined;
  const answeredYes = recent?.answer?.kind === 'ok';
  const entry = useSWR<ProjectDetail | null>(
    projectId ? projectDetailKey(projectId) : null,
    ([, id]: ReturnType<typeof projectDetailKey>) => {
      const out = shared.get(id);
      return out && !out.answer ? out.promise : readProject(id).promise;
    },
    answeredYes ? { ...SWR_POLICY.list60s, revalidateOnMount: false } : SWR_POLICY.list60s,
  );
  // `null` data is what a delete or leave in this tab wrote (see `ProjectApi`).
  const gone = Boolean(projectId) && (entry.data === null || isGoneError(entry.error));
  const unavailable = gone || isSwrReadUnavailable(Boolean(entry.data), entry.error);
  return { project: unavailable ? null : entry.data ?? null, unavailable, gone };
}
