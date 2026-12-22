import { beforeEach, describe, expect, it, vi } from 'vitest';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { KnowledgeBaseApi } = await import('../api');

const STREAM = '/api/v1/knowledgeBase/stream/record/r1';
const LINK = '/api/v1/knowledgeBase/record/r1/download-link';

beforeEach(() => {
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { orgId: 'o1', userId: 'u1' }), refreshToken: 'r' });
});

describe('a scanned PDF: the viewer asks for its OCR text layer, a download does not', () => {
  it('a preview stream asks for the text layer', async () => {
    const api = fakeApi({ [`GET ${STREAM}`]: { status: 200, data: new Blob(['%PDF-'], { type: 'application/pdf' }) } });
    await KnowledgeBaseApi.streamRecord('r1');
    expect(api.sent[0].config.params).toEqual({ textLayer: 'true' });
  });

  it('a converted preview asks only for the conversion', async () => {
    const api = fakeApi({ [`GET ${STREAM}`]: { status: 200, data: new Blob(['%PDF-'], { type: 'application/pdf' }) } });
    await KnowledgeBaseApi.streamRecord('r1', { convertTo: 'application/pdf' });
    expect(api.sent[0].config.params).toEqual({ convertTo: 'application/pdf' });
  });

  it('a download gets the original file', async () => {
    const api = fakeApi({
      [`GET ${LINK}`]: { status: 200, data: { url: null } },
      [`GET ${STREAM}`]: { status: 200, data: new Blob(['%PDF-'], { type: 'application/pdf' }) },
    });
    window.URL.createObjectURL = vi.fn(() => 'blob:x');
    window.URL.revokeObjectURL = vi.fn();
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    await KnowledgeBaseApi.streamDownloadRecord('r1', 'scan.pdf');
    // The link request comes first; with no link, the stream is asked for the original, no text layer.
    expect(api.sent.map((r) => [r.url, r.config.params])).toEqual([
      [LINK, {}],
      [STREAM, {}],
    ]);
  });
});
