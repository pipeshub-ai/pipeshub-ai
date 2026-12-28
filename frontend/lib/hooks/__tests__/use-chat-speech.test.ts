/**
 * Unit tests for the chat speech switcher hooks.
 *
 * These confirm that `useChatSpeechRecognition` and `useChatSpeechSynthesis`
 * route to the server-side implementation when the backend reports a
 * configured TTS/STT provider and fall back to the browser Web Speech API
 * otherwise.
 *
 */

import { describe, it, expect, beforeEach, vi, type Mock } from 'vitest';
import { act, renderHook } from '@testing-library/react';

import { useChatSpeechRecognition } from '../use-chat-speech-recognition';
import { useChatSpeechSynthesis } from '../use-chat-speech-synthesis';

vi.mock('../use-chat-speech-config', () => ({
  useChatSpeechConfig: vi.fn(),
}));
vi.mock('../use-speech-recognition', () => ({
  useSpeechRecognition: vi.fn(),
}));
vi.mock('../use-server-speech-recognition', () => ({
  useServerSpeechRecognition: vi.fn(),
}));
vi.mock('../use-speech-synthesis', () => ({
  useSpeechSynthesis: vi.fn(),
}));
vi.mock('../use-server-speech-synthesis', () => ({
  useServerSpeechSynthesis: vi.fn(),
}));

import { useChatSpeechConfig } from '../use-chat-speech-config';
import { useServerSpeechRecognition } from '../use-server-speech-recognition';
import { useServerSpeechSynthesis } from '../use-server-speech-synthesis';
import { useSpeechRecognition } from '../use-speech-recognition';
import { useSpeechSynthesis } from '../use-speech-synthesis';

const mockedConfig = useChatSpeechConfig as unknown as Mock;
const mockedBrowserStt = useSpeechRecognition as unknown as Mock;
const mockedServerStt = useServerSpeechRecognition as unknown as Mock;
const mockedBrowserTts = useSpeechSynthesis as unknown as Mock;
const mockedServerTts = useServerSpeechSynthesis as unknown as Mock;

const originalUserAgent = navigator.userAgent;
const originalBrave = (navigator as unknown as { brave?: unknown }).brave;

function makeSttResult(label: string) {
  return {
    isListening: false,
    isSupported: true,
    transcript: label,
    interimTranscript: '',
    start: vi.fn(),
    stop: vi.fn(),
    toggle: vi.fn(),
    resetTranscript: vi.fn(),
  };
}

function makeTtsResult(label: string) {
  return {
    isSpeaking: false,
    isSupported: true,
    speak: vi.fn().mockName(`${label}-speak`),
    stop: vi.fn(),
  };
}

describe('useChatSpeechRecognition', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.defineProperty(navigator, 'userAgent', {
      configurable: true,
      value: originalUserAgent,
    });
    Object.defineProperty(navigator, 'brave', {
      configurable: true,
      value: originalBrave,
    });
    mockedBrowserStt.mockReturnValue(makeSttResult('browser'));
    mockedServerStt.mockReturnValue(makeSttResult('server'));
  });

  it('picks the server hook when hasStt === true', () => {
    mockedConfig.mockReturnValue({
      hasStt: true,
      hasTts: false,
      tts: null,
      stt: { provider: 'openAI', model: 'whisper-1' },
      isLoading: false,
      error: null,
    });

    const { result } = renderHook(() => useChatSpeechRecognition());
    expect(result.current.usingServerStt).toBe(true);
    expect(result.current.transcript).toBe('server');
  });

  it('picks the browser hook when hasStt === false', () => {
    mockedConfig.mockReturnValue({
      hasStt: false,
      hasTts: false,
      tts: null,
      stt: null,
      isLoading: false,
      error: null,
    });

    const { result } = renderHook(() => useChatSpeechRecognition());
    expect(result.current.usingServerStt).toBe(false);
    expect(result.current.transcript).toBe('browser');
  });

  it('asks for server STT configuration when browser recognition is unavailable', () => {
    mockedConfig.mockReturnValue({
      hasStt: false,
      hasTts: false,
      tts: null,
      stt: null,
      isLoading: false,
      error: null,
    });
    mockedBrowserStt.mockReturnValue({
      ...makeSttResult('browser'),
      isSupported: false,
    });

    const { result } = renderHook(() => useChatSpeechRecognition());
    expect(result.current.usingServerStt).toBe(false);
    expect(result.current.isSupported).toBe(false);
    expect(result.current.unavailableReason).toBe('stt-not-configured');
  });

  it('needs the check at once only where the button depends on it: a browser that cannot listen by itself', () => {
    mockedConfig.mockReturnValue({ hasStt: false, hasTts: false, tts: null, stt: null, isLoading: false, error: null });
    renderHook(() => useChatSpeechRecognition());
    expect(mockedConfig).toHaveBeenLastCalledWith({ shown: false });

    mockedBrowserStt.mockReturnValue({ ...makeSttResult('browser'), isSupported: false });
    renderHook(() => useChatSpeechRecognition());
    expect(mockedConfig).toHaveBeenLastCalledWith({ shown: true });
  });

  it('needs it at once on a phone: the first touch may be the microphone', () => {
    mockedConfig.mockReturnValue({ hasStt: false, hasTts: false, tts: null, stt: null, isLoading: false, error: null });
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
    renderHook(() => useChatSpeechRecognition());
    vi.unstubAllGlobals();
    expect(mockedConfig).toHaveBeenLastCalledWith({ shown: true });
  });

  it('says the check failed, not "configure a model", when the capabilities check failed', () => {
    mockedConfig.mockReturnValue({
      hasStt: false,
      hasTts: false,
      tts: null,
      stt: null,
      isLoading: false,
      error: new Error('503'),
      checkFailed: true,
    });
    mockedBrowserStt.mockReturnValue({
      ...makeSttResult('browser'),
      isSupported: false,
    });

    const { result } = renderHook(() => useChatSpeechRecognition());
    expect(result.current.isSupported).toBe(false);
    expect(result.current.unavailableReason).toBe('stt-check-failed');
  });

  it('keeps the browser recognizer when the check failed and the browser has one', () => {
    mockedConfig.mockReturnValue({
      hasStt: false,
      hasTts: false,
      tts: null,
      stt: null,
      isLoading: false,
      error: new Error('503'),
      checkFailed: true,
    });

    const { result } = renderHook(() => useChatSpeechRecognition());
    expect(result.current.isSupported).toBe(true);
    expect(result.current.unavailableReason).toBeNull();
    expect(result.current.transcript).toBe('browser');
  });

  it('keeps a running browser dictation when the server check answers in the middle of it', () => {
    const failed = { hasStt: false, hasTts: false, tts: null, stt: null, isLoading: false, error: new Error('503'), checkFailed: true };
    const answered = {
      hasStt: true, hasTts: false, tts: null, stt: { provider: 'openAI', model: 'whisper-1' },
      isLoading: false, error: null, checkFailed: false,
    };
    mockedConfig.mockReturnValue(failed);
    mockedBrowserStt.mockReturnValue({ ...makeSttResult('browser'), isListening: true });
    const { result, rerender } = renderHook(() => useChatSpeechRecognition());
    expect(result.current.usingServerStt).toBe(false);

    mockedConfig.mockReturnValue(answered); // the retry succeeded while the user is dictating
    rerender();
    expect(result.current.usingServerStt).toBe(false);
    expect(result.current.isListening).toBe(true);
    expect(result.current.transcript).toBe('browser');

    mockedBrowserStt.mockReturnValue(makeSttResult('browser')); // the dictation ended
    rerender();
    expect(result.current.usingServerStt).toBe(true);
    expect(result.current.transcript).toBe('server');
  });

  it('a dictation started in the browser keeps its last words when the check answers before they arrive', () => {
    const failed = { hasStt: false, hasTts: false, tts: null, stt: null, isLoading: false, error: new Error('503'), checkFailed: true };
    const answered = {
      hasStt: true, hasTts: false, tts: null, stt: { provider: 'openAI', model: 'whisper-1' },
      isLoading: false, error: null, checkFailed: false,
    };
    const browser = makeSttResult('browser');
    const server = makeSttResult('server');
    mockedConfig.mockReturnValue(failed);
    mockedBrowserStt.mockReturnValue(browser);
    mockedServerStt.mockReturnValue(server);
    const { result, rerender } = renderHook(() => useChatSpeechRecognition());

    act(() => result.current.toggle());
    expect(browser.toggle).toHaveBeenCalledTimes(1);
    expect(server.toggle).not.toHaveBeenCalled();

    // The retry succeeds, and Stop has already cleared isListening: the final words are still to come.
    mockedConfig.mockReturnValue(answered);
    rerender();
    expect(result.current.usingServerStt).toBe(false);
    expect(result.current.transcript).toBe('browser');

    // The composer took the words and reset: the next dictation uses the server.
    act(() => result.current.resetTranscript());
    expect(browser.resetTranscript).toHaveBeenCalledTimes(1);
    expect(result.current.usingServerStt).toBe(true);
    act(() => result.current.toggle());
    expect(server.toggle).toHaveBeenCalledTimes(1);
  });

  it('a reset between phrases does not hand a running dictation to the server', () => {
    const answered = {
      hasStt: true, hasTts: false, tts: null, stt: { provider: 'openAI', model: 'whisper-1' },
      isLoading: false, error: null, checkFailed: false,
    };
    mockedConfig.mockReturnValue({ ...answered, hasStt: false, stt: null, error: new Error('503'), checkFailed: true });
    const { result, rerender } = renderHook(() => useChatSpeechRecognition());
    act(() => result.current.toggle());

    mockedBrowserStt.mockReturnValue({ ...makeSttResult('browser'), isListening: true });
    mockedConfig.mockReturnValue(answered);
    rerender();
    act(() => result.current.resetTranscript());

    expect(result.current.usingServerStt).toBe(false);
    expect(result.current.isListening).toBe(true);
  });

  it('asks for server STT configuration on Brave even when browser recognition is present', () => {
    mockedConfig.mockReturnValue({
      hasStt: false,
      hasTts: false,
      tts: null,
      stt: null,
      isLoading: false,
      error: null,
    });
    Object.defineProperty(navigator, 'brave', {
      configurable: true,
      value: { isBrave: vi.fn() },
    });

    const { result } = renderHook(() => useChatSpeechRecognition());
    expect(result.current.usingServerStt).toBe(false);
    expect(result.current.isSupported).toBe(false);
    expect(result.current.unavailableReason).toBe('stt-not-configured');
  });

  it('asks for server STT configuration on Edge even when browser recognition is present', () => {
    mockedConfig.mockReturnValue({
      hasStt: false,
      hasTts: false,
      tts: null,
      stt: null,
      isLoading: false,
      error: null,
    });
    Object.defineProperty(navigator, 'userAgent', {
      configurable: true,
      value:
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 ' +
        '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0',
    });

    const { result } = renderHook(() => useChatSpeechRecognition());
    expect(result.current.usingServerStt).toBe(false);
    expect(result.current.isSupported).toBe(false);
    expect(result.current.unavailableReason).toBe('stt-not-configured');
  });

  it('stays on the browser hook while capabilities are still loading', () => {
    mockedConfig.mockReturnValue({
      hasStt: true,
      hasTts: false,
      tts: null,
      stt: null,
      isLoading: true,
      error: null,
    });

    const { result } = renderHook(() => useChatSpeechRecognition());
    expect(result.current.usingServerStt).toBe(false);
    expect(result.current.transcript).toBe('browser');
  });
});

describe('useChatSpeechSynthesis', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockedBrowserTts.mockReturnValue(makeTtsResult('browser'));
    mockedServerTts.mockReturnValue(makeTtsResult('server'));
  });

  it('picks the server hook when hasTts === true', () => {
    mockedConfig.mockReturnValue({
      hasStt: false,
      hasTts: true,
      tts: { provider: 'openAI', model: 'tts-1' },
      stt: null,
      isLoading: false,
      error: null,
    });

    const { result } = renderHook(() => useChatSpeechSynthesis());
    expect(result.current.usingServerTts).toBe(true);
  });

  it('picks the browser hook when hasTts === false', () => {
    mockedConfig.mockReturnValue({
      hasStt: false,
      hasTts: false,
      tts: null,
      stt: null,
      isLoading: false,
      error: null,
    });

    const { result } = renderHook(() => useChatSpeechSynthesis());
    expect(result.current.usingServerTts).toBe(false);
  });

  it('keeps a browser playback, and its Stop, when the check answers in the middle of it', () => {
    const failed = { hasStt: false, hasTts: false, tts: null, stt: null, isLoading: false, error: new Error('503'), checkFailed: true };
    mockedConfig.mockReturnValue(failed);
    const speaking = { ...makeTtsResult('browser'), isSpeaking: true };
    mockedBrowserTts.mockReturnValue(speaking);
    const { result, rerender } = renderHook(() => useChatSpeechSynthesis());

    mockedConfig.mockReturnValue({
      ...failed, hasTts: true, tts: { provider: 'openAI', model: 'tts-1' }, error: null, checkFailed: false,
    });
    rerender();
    expect(result.current.usingServerTts).toBe(false);
    expect(result.current.isSpeaking).toBe(true);
    act(() => result.current.stop());
    expect(speaking.stop).toHaveBeenCalledTimes(1);

    mockedBrowserTts.mockReturnValue(makeTtsResult('browser')); // the playback ended
    rerender();
    expect(result.current.usingServerTts).toBe(true);
  });

  it('a playback asked of the browser stays with it when the check answers before it starts speaking', () => {
    const failed = { hasStt: false, hasTts: false, tts: null, stt: null, isLoading: false, error: new Error('503'), checkFailed: true };
    const browser = makeTtsResult('browser');
    const server = makeTtsResult('server');
    mockedConfig.mockReturnValue(failed);
    mockedBrowserTts.mockReturnValue(browser);
    mockedServerTts.mockReturnValue(server);
    const { result, rerender } = renderHook(() => useChatSpeechSynthesis());

    act(() => result.current.speak('hello'));
    expect(browser.speak).toHaveBeenCalledWith('hello');

    // The retry succeeds before the browser reports that it is speaking.
    mockedConfig.mockReturnValue({
      ...failed, hasTts: true, tts: { provider: 'openAI', model: 'tts-1' }, error: null, checkFailed: false,
    });
    rerender();
    expect(result.current.usingServerTts).toBe(false);
    act(() => result.current.stop());
    expect(browser.stop).toHaveBeenCalledTimes(1);
    expect(server.stop).not.toHaveBeenCalled();

    // Stopped: the next playback uses the server.
    expect(result.current.usingServerTts).toBe(true);
    act(() => result.current.speak('again'));
    expect(server.speak).toHaveBeenCalledWith('again');
  });

  it('a playback that ends hands the next one to the server', () => {
    const failed = { hasStt: false, hasTts: false, tts: null, stt: null, isLoading: false, error: new Error('503'), checkFailed: true };
    mockedConfig.mockReturnValue(failed);
    const onEnd = vi.fn();
    const { result, rerender } = renderHook(() => useChatSpeechSynthesis({ onEnd }));
    act(() => result.current.speak('hello'));
    mockedConfig.mockReturnValue({
      ...failed, hasTts: true, tts: { provider: 'openAI', model: 'tts-1' }, error: null, checkFailed: false,
    });
    rerender();
    expect(result.current.usingServerTts).toBe(false);

    const browserOptions = mockedBrowserTts.mock.calls.at(-1)?.[0] as { onEnd: () => void };
    act(() => browserOptions.onEnd());
    expect(onEnd).toHaveBeenCalledTimes(1);
    expect(result.current.usingServerTts).toBe(true);
  });

  describe('a browser playback asked for, when the check then answers', () => {
    const failed = { hasStt: false, hasTts: false, tts: null, stt: null, isLoading: false, error: new Error('503'), checkFailed: true };
    const answered = { ...failed, hasTts: true, tts: { provider: 'openAI', model: 'tts-1' }, error: null, checkFailed: false };

    function pendingBrowserPlayback() {
      const browser = makeTtsResult('browser');
      const server = makeTtsResult('server');
      mockedConfig.mockReturnValue(failed);
      mockedBrowserTts.mockReturnValue(browser);
      mockedServerTts.mockReturnValue(server);
      const view = renderHook(() => useChatSpeechSynthesis());
      act(() => view.result.current.speak('hello'));
      mockedConfig.mockReturnValue(answered);
      view.rerender();
      return { ...view, browser, server };
    }

    it('empty text starts nothing and leaves the playback its source and its Stop', () => {
      const { result, browser, server } = pendingBrowserPlayback();

      act(() => result.current.speak('  '));
      expect(server.speak).not.toHaveBeenCalled();
      expect(result.current.usingServerTts).toBe(false);
      act(() => result.current.stop());
      expect(browser.stop).toHaveBeenCalledTimes(1);
    });

    it('a second Read aloud ends the browser playback before the server speaks', () => {
      const { result, browser, server } = pendingBrowserPlayback();

      act(() => result.current.speak('again'));
      expect(browser.stop).toHaveBeenCalledTimes(1);
      expect(server.speak).toHaveBeenCalledWith('again');
      expect(browser.stop.mock.invocationCallOrder[0]).toBeLessThan(server.speak.mock.invocationCallOrder[0]);
      expect(result.current.usingServerTts).toBe(true);
    });
  });
});
