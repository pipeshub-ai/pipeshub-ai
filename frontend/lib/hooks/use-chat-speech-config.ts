'use client';

import useSWR from 'swr';

import { apiClient } from '@/lib/api';
import { SWR_NS, SWR_POLICY } from '@/lib/api/swr-cache';
import { usePageSettled } from '@/lib/utils/page-opening';

interface SpeechCapabilitySummary {
  provider: string;
  /**
   * Active (default) model id the server will dispatch to. Mirrors
   * `defaultModel`; retained for backwards compatibility with clients that
   * were written before the field was added.
   */
  model: string | null;
  /** Model id the server uses when no explicit override is passed. */
  defaultModel?: string | null;
  /** All models exposed by the active provider config, in admin order. */
  models?: string[];
  /**
   * `true` when the returned config was picked because it is flagged
   * `isDefault` in `aiModels`; `false` when no entry was flagged and the
   * server fell back to the first configured one.
   */
  isDefault?: boolean;
  /** Stable identifier assigned to the config entry by the admin UI. */
  modelKey?: string | null;
  friendlyName?: string | null;
}

interface SpeechCapabilitiesResponse {
  tts: SpeechCapabilitySummary | null;
  stt: SpeechCapabilitySummary | null;
}

export interface ChatSpeechConfig {
  /** True when an admin has configured a server-side STT provider. */
  hasStt: boolean;
  /** True when an admin has configured a server-side TTS provider. */
  hasTts: boolean;
  tts: SpeechCapabilitySummary | null;
  stt: SpeechCapabilitySummary | null;
  /** True while the initial capabilities fetch is in-flight. */
  isLoading: boolean;
  /** Error from the capabilities endpoint, if any. */
  error: unknown;
  /**
   * True when the check failed and nothing is known: neither "configured" nor
   * "not configured". The check is asked again by itself (CHECK_RETRY).
   */
  checkFailed: boolean;
}

const CAPABILITIES_ENDPOINT = '/api/v1/chat/speech/capabilities';

// Local fetcher so capability probes don't fire the global error toast on
// transient backend failures — a missing capability simply means the UI
// should fall back to the browser's Web Speech API.
async function silentCapabilitiesFetcher(): Promise<SpeechCapabilitiesResponse> {
  const { data } = await apiClient.get<SpeechCapabilitiesResponse>(CAPABILITIES_ENDPOINT, {
    suppressErrorToast: true,
  });
  return data;
}

// Under the model-config namespace: adding or removing a TTS/STT model refreshes it.
const CAPABILITIES_KEY = [SWR_NS.aiModelConfig, 'speech'] as const;

// A failed check is asked again a few times, further apart each time (SWR's backoff on
// errorRetryInterval), while the tab is visible. Without it the session kept the failure:
// sessionStable does not retry, so one 503 at sign-in left voice input off until a reload.
// A 401 is still not retried (the root SWRConfig's rule: apiClient owns sign-out).
const CHECK_RETRY = {
  shouldRetryOnError: (error: unknown) => (error as { statusCode?: number } | null)?.statusCode !== 401,
  errorRetryCount: 4,
  errorRetryInterval: 10_000,
} as const;

/**
 * Fetches the server's configured TTS/STT providers so the chat UI can pick
 * between server-backed and browser speech APIs.
 *
 * A failed fetch (network / auth / backend down) leaves `hasStt` and `hasTts`
 * false, so the UX falls back to the browser's Web Speech API rather than
 * breaking the mic / speaker button. It is not the same as "unconfigured":
 * `checkFailed` says the answer is unknown, for the UI that must not then tell
 * the user to configure a model.
 *
 * It only picks what plays or listens once a button is pressed, so a page that
 * opens asks once it has settled. `shown`: a button looks different until it is
 * known (a browser that cannot listen by itself), so it is asked at once.
 */
export function useChatSpeechConfig({ shown = false }: { shown?: boolean } = {}): ChatSpeechConfig {
  const settled = usePageSettled();
  const { data, error, isLoading } = useSWR<SpeechCapabilitiesResponse>(
    shown || settled ? CAPABILITIES_KEY : null,
    silentCapabilitiesFetcher,
    { ...SWR_POLICY.sessionStable, ...CHECK_RETRY },
  );

  const tts = data?.tts ?? null;
  const stt = data?.stt ?? null;

  return {
    hasTts: Boolean(tts),
    hasStt: Boolean(stt),
    tts,
    stt,
    isLoading,
    error,
    checkFailed: Boolean(error) && data === undefined,
  };
}
