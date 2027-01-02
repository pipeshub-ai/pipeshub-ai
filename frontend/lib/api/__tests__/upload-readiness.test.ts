import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.unmock('@/lib/api/upload-readiness');

const get = vi.fn();
vi.mock('@/lib/api', () => ({ apiClient: { get: (...args: unknown[]) => get(...args) } }));

import { clearSessionCache } from '../session-cache';
import { checkUploadReady, refusedPictures, uploadKnownReady } from '../upload-readiness';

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
    expect(uploadKnownReady('attachment')).toBe(true);
    expect(await checkUploadReady('attachment')).toBe(true);
    expect(get).toHaveBeenCalledTimes(2);

    // A new sign-in asks again; a request cancelled with the old one is not an answer.
    clearSessionCache();
    expect(uploadKnownReady('attachment')).toBe(false);
    get.mockRejectedValueOnce({ type: 'REQUEST_CANCELLED', message: 'cancelled' });
    expect(await checkUploadReady('attachment')).toBe(false);
  });

  it('knows the same picture endings as the server, which refuses a whole request over one it was not told about', () => {
    const endingsIn = (file: string) =>
      /const (?:NEEDS_MODEL|PICTURE) =\s*(\/.+\/i);/.exec(readFileSync(resolve(process.cwd(), file), 'utf8'))?.[1];
    const server = endingsIn('../backend/nodejs/apps/src/modules/enterprise_search/utils/default-chat-model.ts');
    expect(server).toBeTruthy();
    expect(endingsIn('lib/api/upload-readiness.ts')).toBe(server);
  });

  it('stops waiting, and remembers nothing, when the session ends before the answer', async () => {
    clearSessionCache();
    get.mockReturnValueOnce(new Promise(() => {})); // what the API client does with an answer for an ended session
    const asked = checkUploadReady('files');
    clearSessionCache();
    expect(await asked).toBe(false);
    expect(uploadKnownReady('files')).toBe(false);
  });

  it('never keeps an answer of the last session, however close to its end it arrives', async () => {
    for (let ticks = 0; ticks < 8; ticks++) {
      let answer: (value: unknown) => void = () => {};
      get.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
      const asked = checkUploadReady('files');
      answer({});
      for (let i = 0; i < ticks; i++) await Promise.resolve();
      clearSessionCache();
      await asked;
      expect(uploadKnownReady('files'), `${ticks} ticks`).toBe(false);
    }
  });

  it('takes out only the pictures, and asks nothing when there are none', async () => {
    const entry = (name: string) => ({ file: new File(['x'], name) });
    const [sheet, photo] = [entry('costs.xlsx'), entry('My Photo.JPG')];
    expect(await refusedPictures([sheet])).toEqual([]);
    expect(get).not.toHaveBeenCalled();

    get.mockRejectedValueOnce({ code: 'SETUP_REQUIRED', details: { missing: ['llm'] } });
    expect(await refusedPictures([sheet, photo])).toEqual([photo]);
    // The person's own file name stays out of the address.
    expect(get.mock.calls[0][1].params).toEqual({ kind: 'files', name: 'file.png' });

    // Connecting a model would not help: the server refuses every file and names all that is missing.
    get.mockRejectedValueOnce({ code: 'SETUP_REQUIRED', details: { missing: ['embedding', 'llm'] } });
    expect(await refusedPictures([sheet, photo])).toEqual([]);

    get.mockResolvedValueOnce({});
    expect(await refusedPictures([sheet, photo])).toEqual([]);
  });
});
