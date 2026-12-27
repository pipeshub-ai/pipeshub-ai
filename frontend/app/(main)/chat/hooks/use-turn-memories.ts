'use client';

import { useEffect, useState } from 'react';
import { ChatApi } from '../api';
import type { DurableAgentRunHandle, TurnMemories } from '../types';

/** The run's ending settles its proposals just after the answer; a read that finds some still settling asks again. */
export const TURN_MEMORIES_RETRY_MS = 1_500;
export const TURN_MEMORIES_READS = 4;

/**
 * What a finished run's turn kept in the viewer's memories (ADR-MEM-03 D2), from any source: the model's
 * `remember`, an engine's, or the after-turn pass that leaves no step in the answer. Null until read, and on a
 * failure, so the answer falls back to its own `remember` steps.
 */
export function useTurnMemories(run: DurableAgentRunHandle | null, enabled: boolean): TurnMemories | null {
  const [read, setRead] = useState<{ runId: string; memories: TurnMemories } | null>(null);
  const agentId = run?.agentId;
  const sessionId = run?.sessionId;
  const runId = run?.runId;
  useEffect(() => {
    if (!enabled || !sessionId || !runId) return undefined;
    const aborted = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const ask = (left: number): void => {
      ChatApi.getRunMemories({ ...(agentId ? { agentId } : {}), sessionId, runId }, aborted.signal).then(
        (memories) => {
          if (aborted.signal.aborted) return;
          setRead({ runId, memories });
          if (memories.settling > 0 && left > 1) timer = setTimeout(() => ask(left - 1), TURN_MEMORIES_RETRY_MS);
        },
        () => undefined,
      );
    };
    ask(TURN_MEMORIES_READS);
    return () => {
      aborted.abort();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [enabled, agentId, sessionId, runId]);
  return read && read.runId === runId ? read.memories : null;
}
