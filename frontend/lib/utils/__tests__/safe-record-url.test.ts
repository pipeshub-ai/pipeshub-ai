import { describe, it, expect } from 'vitest';
import { safeRecordUrl } from '../safe-record-url';

describe('safeRecordUrl', () => {
  it.each([
    'https://acme.atlassian.net/browse/INC-1',
    'http://intranet.example/wiki/Page',
    'HTTPS://Example.com/a?b=c#d',
    '/record/rec-1',
    '/record/rec-1/preview#blockIndex=5',
    'record/rec-1',
    '//cdn.example.com/file.pdf',
  ])('keeps %s', (link) => {
    expect(safeRecordUrl(link)).toBe(link);
  });

  it('trims the spaces around a link', () => {
    expect(safeRecordUrl('  https://example.com/x  ')).toBe('https://example.com/x');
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
    '',
    '   ',
  ])('refuses %j', (link) => {
    expect(safeRecordUrl(link)).toBeUndefined();
  });

  it.each([undefined, null, 42, {}, ['https://example.com']])('refuses a non-string %j', (value) => {
    expect(safeRecordUrl(value)).toBeUndefined();
  });
});
