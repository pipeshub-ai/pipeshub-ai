import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook } from '@testing-library/react';

const get = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({ apiClient: { get } }));

import { useChatSpeechConfig } from '../use-chat-speech-config';
import { clearSessionCache } from '@/lib/api/session-cache';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';
import { PAGE_OPENING, pageOpens } from '@/lib/utils/page-opening';

const NO_SPEECH = { tts: null, stt: null };
const WITH_TTS = { tts: { provider: 'openAI', model: 'tts-1' }, stt: null };
const WITH_STT = { tts: null, stt: { provider: 'openAI', model: 'whisper-1' } };
const failure = (statusCode: number) => Object.assign(new Error('capabilities failed'), { statusCode });

async function settle(ms = 20) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

async function mountComposer() {
  const view = renderHook(() => useChatSpeechConfig().hasTts);
  await settle();
  return view;
}

describe('useChatSpeechConfig cache', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    clearSessionCache();
    get.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('asks the server once per session, quietly', async () => {
    get.mockResolvedValue({ data: NO_SPEECH });
    (await mountComposer()).unmount();
    await settle(3_600_000);
    const view = await mountComposer();

    expect(view.result.current).toBe(false);
    expect(get).toHaveBeenCalledTimes(1);
    expect(get).toHaveBeenCalledWith('/api/v1/chat/speech/capabilities', { suppressErrorToast: true });
  });

  it('waits while the page opens, unless a button looks different until it is known', async () => {
    get.mockResolvedValue({ data: WITH_STT });
    pageOpens();
    const waits = renderHook(() => useChatSpeechConfig());
    await settle(PAGE_OPENING.afterMs - 100);
    expect(get).not.toHaveBeenCalled();
    expect(waits.result.current).toMatchObject({ hasStt: false, checkFailed: false });

    const shown = renderHook(() => useChatSpeechConfig({ shown: true }));
    await settle();
    expect(shown.result.current.hasStt).toBe(true);
    expect(waits.result.current.hasStt).toBe(false);

    await settle(PAGE_OPENING.spreadMs + 100);
    expect(waits.result.current.hasStt).toBe(true);
    expect(get).toHaveBeenCalledTimes(1);
  });

  it('a model write made while the composer is not shown refreshes it on its next mount', async () => {
    get.mockResolvedValue({ data: NO_SPEECH });
    (await mountComposer()).unmount();

    get.mockResolvedValue({ data: WITH_TTS });
    revalidateSwrNamespace(SWR_NS.aiModelConfig);
    const view = await mountComposer();

    expect(get).toHaveBeenCalledTimes(2);
    expect(view.result.current).toBe(true);
  });

  it('a failed check is unknown, not "no model", and is asked again by itself', async () => {
    vi.spyOn(Math, 'random').mockReturnValue(0.5); // SWR's backoff jitter, pinned
    get.mockRejectedValueOnce(failure(503));
    get.mockResolvedValue({ data: WITH_STT });
    const view = renderHook(() => useChatSpeechConfig());
    await settle();

    expect(get).toHaveBeenCalledTimes(1);
    expect(view.result.current.checkFailed).toBe(true);
    expect(view.result.current.hasStt).toBe(false);

    await settle(60_000);
    expect(get).toHaveBeenCalledTimes(2);
    expect(view.result.current.checkFailed).toBe(false);
    expect(view.result.current.hasStt).toBe(true);
  });

  it('gives up after a few tries while the server keeps failing', async () => {
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    get.mockRejectedValue(failure(503));
    const view = renderHook(() => useChatSpeechConfig());
    await settle(3_600_000);

    expect(get).toHaveBeenCalledTimes(5); // the first, then errorRetryCount
    expect(view.result.current.checkFailed).toBe(true);
  });

  it('does not ask again after a 401: apiClient owns sign-out', async () => {
    get.mockRejectedValue(failure(401));
    const view = renderHook(() => useChatSpeechConfig());
    await settle(3_600_000);

    expect(get).toHaveBeenCalledTimes(1);
    expect(view.result.current.checkFailed).toBe(true);
  });

  it('a server that answers "no model" is not a failed check', async () => {
    get.mockResolvedValue({ data: NO_SPEECH });
    const view = renderHook(() => useChatSpeechConfig());
    await settle();

    expect(view.result.current.checkFailed).toBe(false);
  });
});
