import { describe, expect, it, vi } from 'vitest';
import { streamSSEUpload } from '../streaming';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';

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
