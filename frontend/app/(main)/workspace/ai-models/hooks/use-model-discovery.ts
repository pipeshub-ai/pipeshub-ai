'use client';

import { useCallback, useRef, useState } from 'react';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { describeFailure, isUntoldFailure } from '@/lib/api/error-description';
import { i18n } from '@/lib/i18n';
import { AIModelsApi } from '../api';
import type { DiscoveredModel } from '../types';

export function canFetchModels(
  requiredFields: string[],
  values: Record<string, unknown>,
  savedFields: Set<string>,
): boolean {
  return requiredFields.every((name) => {
    if (savedFields.has(name)) return true;
    return String(values[name] ?? '').trim() !== '';
  });
}

/** The sentence the model hint shows when there is no reason a reader can use. */
function discoveryFailedText(): string {
  return i18n.t('errorToast.somethingWentWrongDescription');
}

export function useModelDiscovery() {
  const abortRef = useRef<AbortController | null>(null);
  const [models, setModels] = useState<DiscoveredModel[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [fetched, setFetched] = useState(false);

  const reset = useCallback(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    setModels([]);
    setError(null);
    setWarnings([]);
    setLoading(false);
    setFetched(false);
  }, []);

  const fetchModels = useCallback(async (body: {
    provider: string;
    capability?: string;
    configuration?: Record<string, unknown>;
    modelKey?: string;
    query?: string;
  }) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setLoading(true);
    setError(null);
    try {
      const result = await AIModelsApi.discoverModels(body, controller.signal);
      if (controller.signal.aborted) return;
      setModels(result.models ?? []);
      setWarnings(result.warnings ?? []);
      setFetched(true);
      if (result.errorCode || result.success === false) {
        // The server's reason, never its bare code (`auth_error`), and never
        // technical text (an exception the server passed on as the message).
        setError(getUserFacingErrorMessage({ message: result.message }, discoveryFailedText()));
      }
    } catch (err: unknown) {
      if (controller.signal.aborted || isUntoldFailure(err)) return;
      setError(describeFailure(err, discoveryFailedText()));
      setModels([]);
    } finally {
      if (abortRef.current === controller) setLoading(false);
    }
  }, []);

  return { models, loading, error, warnings, fetched, fetchModels, reset };
}
