'use client';

import { useCallback } from 'react';
import useSWR from 'swr';
import { SWR_NS, SWR_POLICY } from '@/lib/api/swr-cache';
import { AiModeApi } from '../api';
import type { AiModeStatus } from '../ai-mode-types';

/** In the model-config namespace: a model write changes which cards can be chosen, so it refreshes this too. */
export const AI_MODE_STATUS_KEY = [SWR_NS.aiModelConfig, 'ai-mode'] as const;

export interface UseAiModeResult {
  status: AiModeStatus | null;
  loading: boolean;
  error: unknown;
  reload: () => Promise<AiModeStatus | null>;
}

/**
 * `GET /ai-mode`. A failed first read leaves `status` null: nothing is shown as chosen or choosable.
 * A failed refresh keeps the status already shown (`isSwrReadUnavailable`).
 */
export function useAiMode(enabled = true): UseAiModeResult {
  const { data, error, isValidating, mutate } = useSWR(
    enabled ? AI_MODE_STATUS_KEY : null,
    () => AiModeApi.getStatus(),
    SWR_POLICY.sessionStable,
  );
  const reload = useCallback(async () => (await mutate().catch(() => undefined)) ?? null, [mutate]);
  return { status: data ?? null, loading: isValidating, error: error ?? null, reload };
}
