'use client';

import { useCallback, useState } from 'react';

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
  const wantServer = hasTts && !isLoading;

  // The source is chosen when a playback is asked for and kept until it ends,
  // fails or is stopped. The capabilities answer can arrive in the middle of
  // one (late, or on a retry after a failed check), also before the browser
  // has reported that it started speaking; switching then would take the
  // playback's Stop away while the browser keeps speaking.
  const [started, setStarted] = useState<'browser' | 'server' | null>(null);
  const { onEnd, onError } = options;
  const ended = useCallback(() => {
    setStarted(null);
    onEnd?.();
  }, [onEnd]);
  const failed = useCallback(
    (error: string, refusal?: string, cause?: unknown) => {
      setStarted(null);
      onError?.(error, refusal, cause);
    },
    [onError]
  );

  const browser = useSpeechSynthesis({
    lang: options.lang,
    rate: options.rate,
    pitch: options.pitch,
    onEnd: ended,
    onError: failed,
  });
  const server = useServerSpeechSynthesis({
    rate: options.rate,
    onEnd: ended,
    onError: failed,
  });

  const useServer = started ? started === 'server' : wantServer && !browser.isSpeaking;
  const active = useServer ? server : browser;

  const browserSpeak = browser.speak;
  const serverSpeak = server.speak;
  const browserStop = browser.stop;
  const serverStop = server.stop;
  const speak = useCallback(
    (text: string) => {
      // Neither source plays empty text (a message that is only a citation or a rule): nothing starts, so nothing
      // is chosen, and a playback already asked for keeps its source and its Stop.
      if (!text.trim()) return;
      // A playback still held by the other source (asked for, not yet reported as speaking) is ended first, so two
      // voices never play at once.
      if (started && (started === 'server') !== wantServer) (started === 'server' ? serverStop : browserStop)();
      setStarted(wantServer ? 'server' : 'browser');
      (wantServer ? serverSpeak : browserSpeak)(text);
    },
    [wantServer, started, serverSpeak, browserSpeak, serverStop, browserStop]
  );
  const activeStop = active.stop;
  const stop = useCallback(() => {
    activeStop();
    setStarted(null);
  }, [activeStop]);

  return {
    isSpeaking: active.isSpeaking,
    isSupported: active.isSupported,
    speak,
    stop,
    usingServerTts: useServer,
  };
}
