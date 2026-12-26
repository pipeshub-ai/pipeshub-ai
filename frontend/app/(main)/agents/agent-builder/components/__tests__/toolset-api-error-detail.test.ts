import { describe, expect, it } from 'vitest';
import '@/lib/__tests__/test-i18n';
import { apiErrorDetail } from '../toolset-agent-auth-helpers';

const apiFailure = (status: number, code: string) => ({
  type: 'SERVER_ERROR',
  message: 'raw server text',
  statusCode: status,
  originalError: { response: { status, data: { error: { code } } } },
});

describe('apiErrorDetail on the toolset panels', () => {
  it('says the stored settings cannot be read, or that someone else changed them, instead of the server text', () => {
    expect(apiErrorDetail(apiFailure(503, 'CONFIG_UNREADABLE'))).toContain("settings are saved but can't be read");
    expect(apiErrorDetail(apiFailure(409, 'CONFIG_CONFLICT'))).toBe('Someone else changed this. Reload and try again.');
  });

  it('keeps the server text for other errors', () => {
    expect(apiErrorDetail(apiFailure(400, 'BAD_REQUEST'))).not.toContain('Stored settings');
  });
});
