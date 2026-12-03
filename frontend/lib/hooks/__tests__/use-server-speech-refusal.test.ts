/** A speech call met with a refusal only an admin can lift passes the server's words on; any other failure passes none. */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { NOT_ALLOWED_CALL, NOT_ALLOWED_TEXT, withTestAdminRefusals } from '@/lib/api/__tests__/admin-refusals-double';

const post = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({ apiClient: { post } }));

import { useServerSpeechSynthesis } from '../use-server-speech-synthesis';
import { useServerSpeechRecognition } from '../use-server-speech-recognition';

// As the API client's interceptor rejects them: a plain object with a status and the server's words.
const OUTAGE = { type: 'SERVER', statusCode: 500, message: 'The speech service failed.' };
// What the API client rejects with when it drops a request on a sign-out or account switch.
const CANCELLED = { type: 'REQUEST_CANCELLED', message: 'Request was cancelled.' };

withTestAdminRefusals();

beforeEach(() => {
  post.mockReset();
});
afterEach(() => vi.unstubAllGlobals());

describe('reading aloud', () => {
  const read = async (failure: unknown) => {
    post.mockRejectedValue(failure);
    const onError = vi.fn();
    const { result } = renderHook(() => useServerSpeechSynthesis({ onError }));
    act(() => result.current.speak('Hello there.'));
    await waitFor(() => expect(onError).toHaveBeenCalled());
    return onError.mock.calls[0];
  };

  it("hands on the server's reason for a refusal only an admin can lift", async () => {
    expect((await read(NOT_ALLOWED_CALL))[1]).toBe(NOT_ALLOWED_TEXT);
  });

  it('hands on none for any other failure', async () => {
    expect((await read(OUTAGE))[1]).toBeUndefined();
  });

  it('hands on what the request threw, so the caller can say the reason', async () => {
    expect(await read(OUTAGE)).toEqual(['speech-synthesis-failed', undefined, OUTAGE]);
  });

  it('says nothing about a request the client cancelled, and stops speaking', async () => {
    post.mockRejectedValue(CANCELLED);
    const onError = vi.fn();
    const { result } = renderHook(() => useServerSpeechSynthesis({ onError }));
    act(() => result.current.speak('Hello there.'));
    await waitFor(() => expect(post).toHaveBeenCalled());
    await waitFor(() => expect(result.current.isSpeaking).toBe(false));
    expect(onError).not.toHaveBeenCalled();
  });
});

describe('dictation', () => {
  class FakeRecorder {
    static last: FakeRecorder;
    state = 'inactive';
    mimeType = 'audio/webm';
    ondataavailable: ((e: { data: Blob }) => void) | null = null;
    onstop: (() => void) | null = null;
    onerror: (() => void) | null = null;
    constructor() {
      FakeRecorder.last = this;
    }
    static isTypeSupported = () => true;
    start() {
      this.state = 'recording';
    }
    stop() {
      this.state = 'inactive';
      this.ondataavailable?.({ data: new Blob([new Uint8Array(4096)], { type: 'audio/webm' }) });
      this.onstop?.();
    }
  }

  /** Records and stops once with every transcribe call failing with `failure`; resolves once that call settled. */
  const recordOnce = async (failure: unknown) => {
    post.mockRejectedValue(failure);
    vi.stubGlobal('MediaRecorder', FakeRecorder);
    Object.defineProperty(navigator, 'mediaDevices', {
      configurable: true,
      value: { getUserMedia: async () => ({ getTracks: () => [] }) },
    });
    const onError = vi.fn();
    const { result } = renderHook(() => useServerSpeechRecognition({ onError }));
    await act(async () => {
      result.current.start();
      await Promise.resolve();
    });
    await waitFor(() => expect(FakeRecorder.last?.state).toBe('recording'));
    await act(async () => {
      result.current.stop();
      await Promise.resolve();
    });
    await waitFor(() => expect(post).toHaveBeenCalled());
    // Let the rejected request run through the hook's catch.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    return onError;
  };

  const dictate = async (failure: unknown) => {
    const onError = await recordOnce(failure);
    await waitFor(() => expect(onError).toHaveBeenCalled());
    return onError.mock.calls[0];
  };

  it("hands on the server's reason for a refusal only an admin can lift", async () => {
    expect((await dictate(NOT_ALLOWED_CALL))[1]).toBe(NOT_ALLOWED_TEXT);
  });

  it('hands on none for any other failure', async () => {
    expect((await dictate(OUTAGE))[1]).toBeUndefined();
  });

  it('names the failure and hands on what the request threw, so the caller can say the reason', async () => {
    expect(await dictate(OUTAGE)).toEqual(['transcription-failed', undefined, OUTAGE]);
  });

  it('says nothing about a request the client cancelled', async () => {
    const onError = await recordOnce(CANCELLED);
    expect(onError).not.toHaveBeenCalled();
  });
});
