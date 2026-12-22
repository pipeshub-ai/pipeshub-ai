import { AxiosError, type AxiosResponse } from 'axios';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { processError } from '@/lib/api/api-error';
import { en } from '@/lib/__tests__/test-i18n';

const getRecordDetailsForOpen = vi.fn();
vi.mock('@/knowledge-base/api', () => ({
  KnowledgeBaseApi: { getRecordDetailsForOpen: (...args: unknown[]) => getRecordDetailsForOpen(...args) },
}));

import { loadRecordPreview } from '../record-preview';
import { useChatStore } from '../store';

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
  // The chat store's own setters, as every caller passes: a load whose record the chat store no longer shows drops
  // its answer.
  const { setPreviewFile, setPreviewMode } = useChatStore.getState();
  await loadRecordPreview(
    { recordId: `r-${Math.random()}`, recordName: 'notes.pdf', mimeType: 'application/pdf' },
    { setPreviewFile, setPreviewMode },
  );
  return useChatStore.getState().previewFile?.error;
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
    expect(await previewError(apiFailure(409, 'TypeError: Cannot read properties of undefined (reading "id")'))).toBe(
      en.artifacts.previewFailed,
    );
  });
});
