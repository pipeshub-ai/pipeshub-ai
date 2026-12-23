import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.unmock('@/lib/api/upload-readiness');

const get = vi.fn();
vi.mock('@/lib/api', () => ({ apiClient: { get: (...args: unknown[]) => get(...args) } }));

import { checkUploadReady, uploadKnownReady } from '../upload-readiness';

const refusal = { code: 'SETUP_REQUIRED', details: { missing: ['storage'] } };

describe('checkUploadReady', () => {
  beforeEach(() => get.mockReset());

  it('answers false for a setup refusal and true for any other failure, and remembers a ready answer', async () => {
    get.mockRejectedValueOnce(refusal);
    expect(await checkUploadReady('files', ['a.pdf', 'b.PDF', 'c.png'])).toBe(false);
    expect(get.mock.calls[0][1].params).toEqual({ kind: 'files', name: ['x.pdf', 'x.png'] });
    expect(uploadKnownReady('files')).toBe(false);

    get.mockRejectedValueOnce(new Error('network'));
    expect(await checkUploadReady('attachment')).toBe(true);
    expect(uploadKnownReady('attachment')).toBe(false);

    get.mockResolvedValueOnce({ data: { ready: true } });
    expect(await checkUploadReady('attachment')).toBe(true);
    expect(uploadKnownReady('attachment')).toBe(true);
    expect(await checkUploadReady('attachment')).toBe(true);
    expect(get).toHaveBeenCalledTimes(3);
  });
});
