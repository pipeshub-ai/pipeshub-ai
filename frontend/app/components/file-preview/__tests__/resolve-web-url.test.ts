import { describe, it, expect } from 'vitest';
import { resolveWebUrl } from '../resolve-web-url';

describe('resolveWebUrl', () => {
  it('keeps a plain web address and an upload path', () => {
    expect(resolveWebUrl({ origin: 'CONNECTOR', webUrl: 'https://example.com/page' })).toBe('https://example.com/page');
    expect(resolveWebUrl({ origin: 'UPLOAD', webUrl: 'record/r1' })).toBe('/record/r1');
  });

  it.each(['https://user:pw@example.com/', 'javascript:alert(1)', '//evil.example/x', '/\\evil.example/x'])(
    'gives no link for %j',
    (webUrl) => {
      expect(resolveWebUrl({ origin: 'CONNECTOR', webUrl })).toBeNull();
      expect(resolveWebUrl({ origin: 'UPLOAD', webUrl })).toBeNull();
    },
  );

  it('falls back to the next candidate when the first is refused', () => {
    expect(resolveWebUrl({ origin: 'CONNECTOR', webUrl: 'https://example.com/ok' }, 'https://u:p@example.com/'))
      .toBe('https://example.com/ok');
  });
});
