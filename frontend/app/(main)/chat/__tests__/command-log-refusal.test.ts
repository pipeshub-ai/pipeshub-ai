/**
 * "Ask about this" reads a command's log as plain text. A refusal of that read still carries the server's JSON
 * error body, which the row needs to say why (E10a). The backend is faked at the axios adapter, with the body as
 * the raw text a `responseType: 'text'` request receives.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const { useAuthStore } = await import('@/config');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { ChatApi } = await import('../api');
const { failureReason } = await import('../utils/failure-reason');

const run = { sessionId: 'conv-1', runId: 'run-3' };
const LOG = 'GET /api/v1/conversations/conv-1/runs/run-3/commands/t1.0/log';

describe('reading a command log', () => {
  beforeEach(() => {
    useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { orgId: 'o1', userId: 'u1' }) });
  });

  it('returns the log text as it came', async () => {
    fakeApi({ [LOG]: { status: 200, data: '{"not":"parsed"}\nline 2\n' } });
    await expect(ChatApi.getCommandLog(run, 't1.0')).resolves.toBe('{"not":"parsed"}\nline 2\n');
  });

  it("a refused read gives the server's reason and reference, not a generic line", async () => {
    fakeApi({
      [LOG]: {
        status: 403,
        data: JSON.stringify({ error: { code: 'HTTP_FORBIDDEN', message: "Only the chat's owner can read its logs", requestId: 'req-9' } }),
      },
    });
    const error = await ChatApi.getCommandLog(run, 't1.0').catch((e: unknown) => e);
    expect(failureReason(error)).toBe("Only the chat's owner can read its logs. Reference: req-9");
  });

  it('a refusal whose body is not JSON falls back to the plain line for its status', async () => {
    fakeApi({ [LOG]: { status: 404, data: 'Not Found' } });
    const error = await ChatApi.getCommandLog(run, 't1.0').catch((e: unknown) => e);
    expect(failureReason(error)).toBe('The requested resource was not found.');
  });
});
