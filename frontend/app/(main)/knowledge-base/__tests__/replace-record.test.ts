import { describe, expect, it, vi } from 'vitest';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { KnowledgeBaseApi } = await import('../api');

describe('replacing a file', () => {
  it('has no client time limit, so a slow upload is not cut off', async () => {
    useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { orgId: 'o1', userId: 'u1' }), refreshToken: 'r' });
    const api = fakeApi({ 'PUT /api/v1/knowledgeBase/record/r1': { status: 200, data: {} } });
    await KnowledgeBaseApi.replaceRecord('r1', new File(['x'], 'report.pdf'));
    expect(api.sent).toHaveLength(1);
    expect(api.sent[0].config.timeout).toBe(0);
  });
});
