import { describe, expect, it, vi } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

const getConfig = vi.hoisted(() => vi.fn());
vi.mock('../../../../workspace/web-search/api', () => ({ WebSearchApi: { getConfig } }));

const { useWebSearchConfig } = await import('../use-web-search-config');

describe('useWebSearchConfig, when the providers cannot be read', () => {
  it("holds the server's reason: a ProcessedError is not an Error, so its words used to be dropped", async () => {
    getConfig.mockRejectedValue({ type: 'AUTHORIZATION_ERROR', statusCode: 403, message: 'Web search is turned off for your organization' });
    const { result } = renderHook(() => useWebSearchConfig());
    await waitFor(() => expect(result.current.error).toBe('Web search is turned off for your organization.'));
  });

  it('keeps the reference an admin can find the failure by', async () => {
    getConfig.mockRejectedValue({
      type: 'SERVER_ERROR',
      statusCode: 503,
      message: 'Web search settings are being updated',
      requestId: 'req-31',
    });
    const { result } = renderHook(() => useWebSearchConfig());
    await waitFor(() => expect(result.current.error).toBe('Web search settings are being updated. Reference: req-31'));
  });

  it('holds the translated generic line for our own error, never its text', async () => {
    getConfig.mockRejectedValue(new TypeError('providers.map is not a function'));
    const { result } = renderHook(() => useWebSearchConfig());
    await waitFor(() => expect(result.current.error).toBe('Couldn’t load web search providers.'));
  });
});
