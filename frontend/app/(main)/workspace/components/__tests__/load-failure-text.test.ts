/**
 * The inline line for something that failed to load: our sentence, then the
 * server's reason. Several of those sentences carry no full stop in any locale
 * ("Could not load your agent sign-ins"), and running the reason on after them
 * reads as one broken sentence.
 */
import { describe, expect, it } from 'vitest';
import { ErrorType, type ProcessedError } from '@/lib/api/api-error';
import { loadFailureText } from '../load-failure-text';

const refused: ProcessedError = {
  type: ErrorType.AUTHORIZATION_ERROR,
  statusCode: 403,
  message: 'Agent sign-in is turned off for this organization',
  requestId: 'req-1',
};
const reason = 'Agent sign-in is turned off for this organization. Reference: req-1';

describe('loadFailureText', () => {
  it('ends our sentence before the reason when it has no full stop of its own', () => {
    expect(loadFailureText('Could not load your agent sign-ins', refused)).toBe(
      `Could not load your agent sign-ins. ${reason}`
    );
  });

  it("ends it with the script's own full stop", () => {
    expect(loadFailureText('加载代理登录失败', refused)).toBe(`加载代理登录失败。 ${reason}`);
    expect(loadFailureText('एजेंट साइन-इन लोड नहीं हो सके', refused)).toBe(
      `एजेंट साइन-इन लोड नहीं हो सके। ${reason}`
    );
  });

  it('leaves a sentence that already ends as it is', () => {
    expect(loadFailureText('Failed to load scopes.', refused)).toBe(`Failed to load scopes. ${reason}`);
    expect(loadFailureText('权限加载失败。', refused)).toBe(`权限加载失败。 ${reason}`);
  });

  it('shows only our sentence, unchanged, when the reason is technical or missing', () => {
    expect(loadFailureText('Could not load your agent sign-ins', new Error('Request failed with status code 500'))).toBe(
      'Could not load your agent sign-ins'
    );
    expect(loadFailureText('Could not load your agent sign-ins', undefined)).toBe('Could not load your agent sign-ins');
  });
});
