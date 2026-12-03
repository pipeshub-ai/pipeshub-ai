import { AxiosError, type AxiosResponse } from 'axios';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { processError } from '@/lib/api/api-error';
import { i18n } from '@/lib/i18n';

const getRecordDetailsForOpen = vi.fn();
vi.mock('@/knowledge-base/api', () => ({
  KnowledgeBaseApi: { getRecordDetailsForOpen: (...args: unknown[]) => getRecordDetailsForOpen(...args) },
}));

import { loadRecordPreview } from '../record-preview';
import type { ChatPreviewFile } from '../store';

/** What apiClient rejects with: a ProcessedError (a plain object, not an Error). */
function apiFailure(status: number, message: string) {
  const err = new AxiosError('Request failed');
  err.response = {
    status,
    data: { error: { code: 'RECORD_NOT_READY', message } },
    headers: {},
    statusText: '',
    config: {},
  } as unknown as AxiosResponse;
  return processError(err);
}

async function previewError(rejection: unknown): Promise<string | undefined> {
  getRecordDetailsForOpen.mockRejectedValueOnce(rejection);
  const files: (ChatPreviewFile | null)[] = [];
  await loadRecordPreview(
    { recordId: `r-${Math.random()}`, recordName: 'notes.pdf', mimeType: 'application/pdf' },
    { setPreviewFile: (f) => files.push(f), setPreviewMode: () => {} },
  );
  return files.at(-1)?.error;
}

describe('the chat file preview names why a record could not open', () => {
  beforeEach(() => {
    getRecordDetailsForOpen.mockReset();
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });

  it("shows the server's reason from an API failure", async () => {
    expect(await previewError(apiFailure(409, 'This record is still being indexed.'))).toBe(
      'This record is still being indexed.',
    );
  });

  it('shows the translated fallback for technical server text', async () => {
    const fallback = i18n.t('chat.cannotLoadSource');
    expect(fallback).not.toBe('chat.cannotLoadSource');
    expect(await previewError(apiFailure(409, 'TypeError: Cannot read properties of undefined (reading "id")'))).toBe(
      fallback,
    );
  });
});
