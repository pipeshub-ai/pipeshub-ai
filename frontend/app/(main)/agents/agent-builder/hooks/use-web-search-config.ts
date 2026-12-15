'use client';

import { useCallback, useEffect, useState } from 'react';
import { isProcessedError } from '@/lib/api/api-error';
import { describeFailure } from '@/lib/api/error-description';
import { i18n } from '@/lib/i18n';
import { WebSearchApi } from '../../../workspace/web-search/api';
import type { ConfiguredWebSearchProvider } from '../../../workspace/web-search/types';

export interface UseWebSearchConfigResult {
  configuredProviders: ConfiguredWebSearchProvider[];
  loading: boolean;
  error: string | null;
  reload: () => Promise<void>;
}

/** Wraps WebSearchApi.getConfig with a tiny loading/error state for builder-side UIs. */
export function useWebSearchConfig(enabled: boolean = true): UseWebSearchConfigResult {
  const [configuredProviders, setConfiguredProviders] = useState<ConfiguredWebSearchProvider[]>([]);
  const [loading, setLoading] = useState<boolean>(enabled);
  const [error, setError] = useState<string | null>(null);

  const reload = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const config = await WebSearchApi.getConfig();
      setConfiguredProviders(config.providers);
    } catch (e) {
      // The server's reason when it wrote one for a reader, with the reference an admin can find it by;
      // for our own error, only the generic line.
      setError(describeFailure(isProcessedError(e) ? e : null, i18n.t('agentBuilder.webSearchLoadFailed')));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!enabled) return;
    void reload();
  }, [enabled, reload]);

  return { configuredProviders, loading, error, reload };
}
