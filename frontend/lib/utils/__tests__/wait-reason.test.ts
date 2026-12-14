import { describe, expect, it } from 'vitest';
import { isWaitReasonShown, isWaitReasonText } from '../wait-reason';
import { isRateLimitPause } from '../rate-limit-pause';

const WAIT = 'Waiting for parsing capacity. Indexing continues automatically.';

describe('isWaitReasonShown', () => {
  it.each(['QUEUED', 'IN_PROGRESS'])('shows the wait reason on a %s record', (status) => {
    expect(isWaitReasonShown(status, WAIT)).toBe(true);
  });

  it.each(['COMPLETED', 'FAILED', 'NOT_STARTED', 'AUTO_INDEX_OFF', undefined, null])(
    'hides it on %s',
    (status) => {
      expect(isWaitReasonShown(status, WAIT)).toBe(false);
    },
  );

  it('hides other reasons and empty ones', () => {
    expect(isWaitReasonShown('QUEUED', 'Indexing failed, will retry')).toBe(false);
    expect(isWaitReasonShown('IN_PROGRESS', 'Some other reason')).toBe(false);
    expect(isWaitReasonShown('QUEUED', '')).toBe(false);
    expect(isWaitReasonShown('QUEUED', '  ')).toBe(false);
    expect(isWaitReasonShown('QUEUED', null)).toBe(false);
    expect(isWaitReasonShown('QUEUED', undefined)).toBe(false);
  });

  it('leaves the rate limit pause rule as it was', () => {
    expect(isRateLimitPause('IN_PROGRESS', WAIT)).toBe(false);
    expect(isRateLimitPause('QUEUED', WAIT)).toBe(false);
    expect(isRateLimitPause('QUEUED', 'x is limiting how often PipesHub can read from it')).toBe(true);
  });
});

describe('isWaitReasonText', () => {
  it('knows the wait text on any status, and nothing else', () => {
    expect(isWaitReasonText(WAIT)).toBe(true);
    expect(isWaitReasonText(`  ${WAIT}`)).toBe(true);
    expect(isWaitReasonText('Indexing failed, will retry')).toBe(false);
    expect(isWaitReasonText('')).toBe(false);
    expect(isWaitReasonText(null)).toBe(false);
  });
});
