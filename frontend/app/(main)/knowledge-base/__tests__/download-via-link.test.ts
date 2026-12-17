import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

const desktop = vi.hoisted(() => ({ on: false }));
vi.mock('@/lib/electron', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/electron')>()),
  isElectron: () => desktop.on,
}));

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { KnowledgeBaseApi } = await import('../api');

const LINK = '/api/v1/knowledgeBase/record/r1/download-link';
const STREAM = '/api/v1/knowledgeBase/stream/record/r1';
const SIGNED = 'https://bucket.s3.us-east-1.amazonaws.com/o1/r1.pdf?X-Amz-Expires=300&X-Amz-Signature=abc';

let clicked: string[];
let createObjectURL: ReturnType<typeof vi.fn>;

beforeEach(() => {
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { orgId: 'o1', userId: 'u1' }), refreshToken: 'r' });
  clicked = [];
  createObjectURL = vi.fn(() => 'blob:x');
  window.URL.createObjectURL = createObjectURL as unknown as typeof window.URL.createObjectURL;
  window.URL.revokeObjectURL = vi.fn();
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    clicked.push(this.href);
  });
});

afterEach(() => {
  desktop.on = false;
  vi.restoreAllMocks();
});

describe('a download is saved by the browser from a link, not built as a Blob in the tab', () => {
  it('a signed storage link is opened by navigation: no stream request and no Blob', async () => {
    const api = fakeApi({ [`GET ${LINK}`]: { status: 200, data: { url: SIGNED } } });
    await KnowledgeBaseApi.streamDownloadRecord('r1', 'report.pdf');
    expect(api.count(`GET ${STREAM}`)).toBe(0);
    expect(createObjectURL).not.toHaveBeenCalled();
    expect(clicked).toEqual([SIGNED]);
  });

  it('a link to the API itself (local storage) is opened against the API origin', async () => {
    fakeApi({ [`GET ${LINK}`]: { status: 200, data: { url: '/api/v1/knowledgeBase/record/r1/download?token=t' } } });
    await KnowledgeBaseApi.streamDownloadRecord('r1', 'report.pdf');
    expect(createObjectURL).not.toHaveBeenCalled();
    expect(clicked).toEqual([`${window.location.origin}/api/v1/knowledgeBase/record/r1/download?token=t`]);
  });

  it('a link to the API keeps the path of an API base that has one', async () => {
    vi.stubEnv('NEXT_PUBLIC_API_BASE_URL', 'https://example.test/pipeshub/');
    try {
      fakeApi({ [`GET ${LINK}`]: { status: 200, data: { url: '/api/v1/knowledgeBase/record/r1/download?token=t' } } });
      await KnowledgeBaseApi.streamDownloadRecord('r1', 'report.pdf');
      expect(clicked).toEqual(['https://example.test/pipeshub/api/v1/knowledgeBase/record/r1/download?token=t']);
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it('the version asked for goes to the link request', async () => {
    const api = fakeApi({ [`GET ${LINK}`]: { status: 200, data: { url: SIGNED } } });
    await KnowledgeBaseApi.streamDownloadRecord('r1', 'report.pdf', { version: 3 });
    expect(api.sent[0].url).toBe(LINK);
    expect(api.sent[0].config.params).toEqual({ version: 3 });
  });

  it('no link (a connector record, an artifact, signing off): the file is read through the stream as before', async () => {
    const api = fakeApi({
      [`GET ${LINK}`]: { status: 200, data: { url: null } },
      [`GET ${STREAM}`]: { status: 200, data: new Blob(['%PDF-'], { type: 'application/pdf' }) },
    });
    await KnowledgeBaseApi.streamDownloadRecord('r1', 'report.pdf');
    expect(api.count(`GET ${LINK}`)).toBe(1);
    expect(api.count(`GET ${STREAM}`)).toBe(1);
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(clicked).toEqual(['blob:x']);
  });

  it('a refused link is an error, never a second try through the stream', async () => {
    const api = fakeApi({ [`GET ${LINK}`]: { status: 404, data: { error: 'Record not found' } } });
    await expect(KnowledgeBaseApi.streamDownloadRecord('r1', 'report.pdf')).rejects.toBeTruthy();
    expect(api.count(`GET ${STREAM}`)).toBe(0);
    expect(clicked).toEqual([]);
  });

  describe('on a page served over https', () => {
    const dom = (globalThis as unknown as { jsdom: { reconfigure(options: { url: string }): void } }).jsdom;
    let pageUrl: string;
    beforeEach(() => {
      pageUrl = window.location.href;
      dom.reconfigure({ url: 'https://app.example.test/knowledge-base' });
    });
    afterEach(() => dom.reconfigure({ url: pageUrl }));

    it('an http storage link, which the browser would block, is not opened: the file is read through the stream', async () => {
      const api = fakeApi({
        [`GET ${LINK}`]: { status: 200, data: { url: 'http://minio.internal:9000/bucket/o1/r1.pdf?X-Amz-Expires=300' } },
        [`GET ${STREAM}`]: { status: 200, data: new Blob(['%PDF-'], { type: 'application/pdf' }) },
      });
      await KnowledgeBaseApi.streamDownloadRecord('r1', 'report.pdf');
      expect(api.count(`GET ${STREAM}`)).toBe(1);
      expect(clicked).toEqual(['blob:x']);
    });

    it('an https storage link is still opened', async () => {
      const api = fakeApi({ [`GET ${LINK}`]: { status: 200, data: { url: SIGNED } } });
      await KnowledgeBaseApi.streamDownloadRecord('r1', 'report.pdf');
      expect(api.count(`GET ${STREAM}`)).toBe(0);
      expect(clicked).toEqual([SIGNED]);
    });
  });

  it('the desktop app asks for no link and keeps the stream', async () => {
    desktop.on = true;
    const api = fakeApi({
      [`GET ${STREAM}`]: { status: 200, data: new Blob(['%PDF-'], { type: 'application/pdf' }) },
    });
    await KnowledgeBaseApi.streamDownloadRecord('r1', 'report.pdf');
    expect(api.count(`GET ${LINK}`)).toBe(0);
    expect(api.count(`GET ${STREAM}`)).toBe(1);
    expect(clicked).toEqual(['blob:x']);
  });
});
