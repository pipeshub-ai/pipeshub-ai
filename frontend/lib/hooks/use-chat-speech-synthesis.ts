'use client';

import { useChatSpeechConfig } from './use-chat-speech-config';
import { useServerSpeechSynthesis } from './use-server-speech-synthesis';
import { useSpeechSynthesis } from './use-speech-synthesis';

interface UseChatSpeechSynthesisOptions {
  lang?: string;
  rate?: number;
  pitch?: number;
  onEnd?: () => void;
  /**
   * `refusal` is the server's words when a server call met a refusal only an admin can lift;
   * `cause` is what a failed server call threw.
   */
  onError?: (error: string, refusal?: string, cause?: unknown) => void;
}

interface UseChatSpeechSynthesisReturn {
  isSpeaking: boolean;
  isSupported: boolean;
  speak: (text: string) => void;
  stop: () => void;
  /** Diagnostic flag; true when the current output source is the server TTS route. */
  usingServerTts: boolean;
}

/**
 * Composite text-to-speech hook used by the chat UI.
 *
 * When the backend reports a configured TTS provider we POST to
 * `/api/v1/chat/speak` and play the returned audio blob; otherwise the
 * browser's `window.speechSynthesis` is used. Both underlying hooks are
 * called unconditionally (stable hook order).
 */
export function useChatSpeechSynthesis(
  options: UseChatSpeechSynthesisOptions = {}
): UseChatSpeechSynthesisReturn {
  const { hasTts, isLoading } = useChatSpeechConfig();

  const browser = useSpeechSynthesis({
    lang: options.lang,
    rate: options.rate,
    pitch: options.pitch,
    onEnd: options.onEnd,
    onError: options.onError,
  });
  const server = useServerSpeechSynthesis({
    rate: options.rate,
    onEnd: options.onEnd,
    onError: options.onError,
  });

  // A playback the browser is speaking stays with it until it ends: the
  // capabilities answer can arrive in the middle of one (late, or on a retry
  // after a failed check), and switching then would take its Stop away while
  // the browser keeps speaking.
  const useServer = hasTts && !isLoading && !browser.isSpeaking;
  const active = useServer ? server : browser;

  return {
    isSpeaking: active.isSpeaking,
    isSupported: active.isSupported,
    speak: active.speak,
    stop: active.stop,
    usingServerTts: useServer,
  };
}
