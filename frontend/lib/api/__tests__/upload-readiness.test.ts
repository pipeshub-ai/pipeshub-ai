import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.unmock('@/lib/api/upload-readiness');

const get = vi.fn();
vi.mock('@/lib/api', () => ({ apiClient: { get: (...args: unknown[]) => get(...args) } }));
const ends = vi.hoisted((): Array<() => void> => []);
vi.mock('@/lib/api/session-cache', () => ({ onSessionEnd: (reset: () => void) => ends.push(reset) }));

import { checkUploadReady, uploadKnownReady } from '../upload-readiness';

const refusal = { code: 'SETUP_REQUIRED', details: { missing: ['storage'] } };

describe('checkUploadReady', () => {
  beforeEach(() => get.mockReset());

  it('answers false for a setup refusal and true for any other failure, and remembers a ready answer', async () => {
    get.mockRejectedValueOnce(refusal);
    expect(await checkUploadReady('files')).toBe(false);
    expect(get.mock.calls[0][1].params).toEqual({ kind: 'files' });
    expect(uploadKnownReady('files')).toBe(false);

    get.mockRejectedValueOnce(new Error('network'));
    expect(await checkUploadReady('attachment')).toBe(true);
    expect(uploadKnownReady('attachment')).toBe(false);

    get.mockResolvedValueOnce({ data: { ready: true } });
    expect(await checkUploadReady('attachment')).toBe(true);
    expect(uploadKnownReady('attachment')).toBe(true);
    expect(await checkUploadReady('attachment')).toBe(true);
    expect(get).toHaveBeenCalledTimes(3);

    // A new sign-in asks again; a request cancelled with the old one is not an answer.
    ends.forEach((reset) => reset());
    expect(uploadKnownReady('attachment')).toBe(false);
    get.mockRejectedValueOnce({ type: 'REQUEST_CANCELLED', message: 'cancelled' });
    expect(await checkUploadReady('attachment')).toBe(false);
  });
});
