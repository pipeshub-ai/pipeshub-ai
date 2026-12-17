import { describe, expect, it, vi } from 'vitest';
import { streamSSEUpload } from '../streaming';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import { dropRefusedUpload, useUploadStore } from '@/lib/store/upload-store';

describe('streamSSEUpload refused for missing setup', () => {
  it('opens the setup card, as the API client does', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({ error: { code: 'SETUP_REQUIRED', details: { missing: ['storage'] } } }),
          { status: 424, headers: { 'content-type': 'application/json' } },
        ),
      ),
    );
    const onError = vi.fn();
    await streamSSEUpload('/api/v1/knowledgeBase/kb/upload', new FormData(), { onEvent: vi.fn(), onError });
    expect(useSetupRequiredStore.getState().missing).toEqual(['storage']);
    expect(onError).toHaveBeenCalled();
    vi.unstubAllGlobals();
  });
});

describe('dropRefusedUpload', () => {
  it('leaves no row behind for the refused files, and keeps the others', () => {
    const row = (id: string) => ({ id, name: id, type: 'file' as const, size: 1, knowledgeBaseId: 'kb', parentId: null, uploadId: 'u' });
    useUploadStore.getState().addItems([row('refused'), row('other')]);
    dropRefusedUpload('u', ['refused']);
    expect(useUploadStore.getState().items.map((i) => i.id)).toEqual(['other']);
    useUploadStore.getState().clearAll();
  });
});
