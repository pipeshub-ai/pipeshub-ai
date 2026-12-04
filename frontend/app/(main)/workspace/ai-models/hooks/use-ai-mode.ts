'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { AiModeApi } from '../api';
import type { AiModeStatus } from '../ai-mode-types';

export interface UseAiModeResult {
  status: AiModeStatus | null;
  loading: boolean;
  error: unknown;
  reload: () => Promise<AiModeStatus | null>;
}

/** `GET /ai-mode`. A failed read leaves `status` null: nothing is shown as chosen or choosable. */
export function useAiMode(enabled = true): UseAiModeResult {
  const [status, setStatus] = useState<AiModeStatus | null>(null);
  const [loading, setLoading] = useState(enabled);
  const [error, setError] = useState<unknown>(null);
  const latest = useRef(0);

  const reload = useCallback(async () => {
    const call = ++latest.current;
    setLoading(true);
    setError(null);
    try {
      const next = await AiModeApi.getStatus();
      if (call !== latest.current) return null;
      setStatus(next);
      return next;
    } catch (err: unknown) {
      if (call !== latest.current) return null;
      setStatus(null);
      setError(err);
      return null;
    } finally {
      if (call === latest.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (enabled) void reload();
  }, [enabled, reload]);

  return { status, loading, error, reload };
}
