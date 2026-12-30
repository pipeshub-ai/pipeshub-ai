import { describe, it, expect } from 'vitest';
import { safeRecordUrl } from '../safe-record-url';

describe('safeRecordUrl', () => {
  it.each([
    ['https://acme.atlassian.net/browse/INC-1', 'https://acme.atlassian.net/browse/INC-1'],
    ['http://intranet.example/wiki/Page', 'http://intranet.example/wiki/Page'],
    ['HTTPS://Example.com/a?b=c#d', 'https://example.com/a?b=c#d'],
    ['  https://example.com/x  ', 'https://example.com/x'],
    ['/record/rec-1', '/record/rec-1'],
    ['/record/rec-1/preview#blockIndex=5', '/record/rec-1/preview#blockIndex=5'],
    ['/record/rec-1?orgId=o1', '/record/rec-1?orgId=o1'],
    ['record/rec-1', '/record/rec-1'],
  ])('keeps %j as %j', (link, expected) => {
    expect(safeRecordUrl(link)).toBe(expected);
  });

  it.each([
    'javascript:alert(1)',
    'JaVaScRiPt:alert(1)',
    '  javascript:alert(1)',
    '\tjavascript:alert(1)',
    'java\tscript:alert(1)',
    'java\nscript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'vbscript:msgbox(1)',
    'file:///etc/passwd',
    'blob:https://example.com/0f0',
    'ftp://example.com/x',
    'https://user:pw@example.com/',
    'https://user@example.com/',
    'https:user:pw@example.com/',
    'https:',
    'https:/',
    'ht\ttps:',
    'ht\ntps:/',
    'java\tscript:alert(1)',
    '\u0001https:',
    '/record/r1\u007f',
    'http:',
    'mailto:',
    '//evil.example/phish',
    '/\\evil.example/phish',
    '\\\\evil.example/phish',
    '/\t/evil.example',
    '/\n/evil.example',
    '',
    '   ',
  ])('refuses %j', (link) => {
    expect(safeRecordUrl(link)).toBeUndefined();
  });

  it.each([undefined, null, 42, {}, ['https://example.com']])('refuses a non-string %j', (value) => {
    expect(safeRecordUrl(value)).toBeUndefined();
  });
});
