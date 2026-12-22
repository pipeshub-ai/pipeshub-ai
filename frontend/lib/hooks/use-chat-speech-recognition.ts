'use client';

import { isElectron } from '@/lib/electron';

import { useChatSpeechConfig } from './use-chat-speech-config';
import { useServerSpeechRecognition } from './use-server-speech-recognition';
import { useSpeechRecognition } from './use-speech-recognition';

interface NavigatorWithBrave extends Navigator {
  brave?: {
    isBrave?: () => Promise<boolean>;
  };
}

interface UseChatSpeechRecognitionOptions {
  lang?: string;
  continuous?: boolean;
  interimResults?: boolean;
  /**
   * `refusal` is the server's words when a server call met a refusal only an admin can lift;
   * `cause` is what a failed server call threw.
   */
  onError?: (error: string, refusal?: string, cause?: unknown) => void;
}

interface UseChatSpeechRecognitionReturn {
  isListening: boolean;
  isSupported: boolean;
  transcript: string;
  interimTranscript: string;
  start: () => void;
  stop: () => void;
  toggle: () => void;
  resetTranscript: () => void;
  /** Diagnostic flag; true when the current transcript source is the server STT route. */
  usingServerStt: boolean;
  /**
   * Voice input requires a configured server STT provider when the browser
   * path is unavailable: Electron's packaged `app://` origin cannot use
   * Chrome's upstream speech service, Brave/Edge should always use our
   * server STT path, and some browsers do not expose the Web Speech
   * recognizer at all. `'stt-not-configured'` when no provider is set;
   * `'stt-loading'` while the capabilities probe is still in flight;
   * `'stt-check-failed'` when the probe failed, so whether a provider is set
   * is not known (the probe is asked again by itself);
   * `null` when voice input is available.
   */
  unavailableReason: 'stt-not-configured' | 'stt-loading' | 'stt-check-failed' | null;
}

function isBraveBrowser(): boolean {
  if (typeof navigator === 'undefined') return false;
  return Boolean((navigator as NavigatorWithBrave).brave?.isBrave);
}

function isEdgeBrowser(): boolean {
  if (typeof navigator === 'undefined') return false;
  return /\b(?:Edg|EdgA|EdgiOS|Edge)\//.test(navigator.userAgent);
}

/**
 * Composite speech-recognition hook used by the chat UI.
 *
 * - When an admin has configured an STT provider under `/services/aiModels`,
 *   audio is recorded via `MediaRecorder` and uploaded to
 *   `POST /api/v1/chat/transcribe`.
 * - Otherwise, the browser's native `window.SpeechRecognition` is used.
 *
 * We intentionally call **both** underlying hooks on every render (React
 * requires a stable hook-call order); only the active one is started and its
 * state is exposed via the returned object.
 */
export function useChatSpeechRecognition(
  options: UseChatSpeechRecognitionOptions = {}
): UseChatSpeechRecognitionReturn {
  const { hasStt, isLoading, checkFailed } = useChatSpeechConfig();

  const browser = useSpeechRecognition(options);
  const server = useServerSpeechRecognition({
    lang: options.lang,
    onError: options.onError,
  });

  // While the capabilities request is still loading we default to the browser
  // hook so the mic button never locks up waiting on a backend round-trip.
  // A dictation the browser recognizer is running stays with it until it
  // stops: the capabilities answer can arrive in the middle of one (late, or
  // on a retry after a failed check), and switching then would leave the
  // recognizer running with nothing showing it or reading its transcript.
  const useServer = hasStt && !isLoading && !browser.isListening;
  const active = useServer ? server : browser;

  // In Electron the browser path is non-functional regardless of what
  // `window.SpeechRecognition` reports: Chromium ships the API surface,
  // but the upstream Google speech endpoint rejects requests from the
  // `app://` origin / missing API key, so the recognizer ends ~instantly
  // after `start()`. Brave and Edge should also use the configured server STT
  // route instead of the browser recognizer. Some browsers expose no
  // recognizer at all. Surface these cases to the UI so the mic button can be
  // disabled with an explanatory "configure STT" tooltip instead of silently
  // failing. A probe that failed is not "no provider": the tooltip then says
  // the check could not be made, not to configure a model that may be set.
  const requiresServerStt =
    isElectron() || isBraveBrowser() || isEdgeBrowser() || !browser.isSupported;
  const unavailableReason: UseChatSpeechRecognitionReturn['unavailableReason'] =
    requiresServerStt && !useServer
      ? isLoading
        ? 'stt-loading'
        : checkFailed
          ? 'stt-check-failed'
          : 'stt-not-configured'
      : null;

  return {
    isListening: active.isListening,
    isSupported: unavailableReason ? false : active.isSupported,
    transcript: active.transcript,
    interimTranscript: active.interimTranscript,
    start: active.start,
    stop: active.stop,
    toggle: active.toggle,
    resetTranscript: active.resetTranscript,
    usingServerStt: useServer,
    unavailableReason,
  };
}
