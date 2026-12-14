import { describe, it, expect, vi } from 'vitest';
import { openRecordSource } from '../open-record-source';

const open = (webUrl: string) => {
  const openWindow = vi.fn();
  const navigateCurrentWindow = vi.fn();
  return openRecordSource(
    { recordId: 'r1', connector: 'CONFLUENCE', webUrl },
    { openWindow, navigateCurrentWindow, electronApi: {} as never },
  ).then((result) => ({ result, openWindow, navigateCurrentWindow }));
};

describe('openRecordSource and the record link scheme', () => {
  it('opens an https link', async () => {
    const { result, openWindow } = await open('https://acme.atlassian.net/wiki/x');
    expect(result).toEqual({ opened: 'web', url: 'https://acme.atlassian.net/wiki/x' });
    expect(openWindow).toHaveBeenCalledTimes(1);
    expect(openWindow.mock.calls[0][0]).toBe('https://acme.atlassian.net/wiki/x');
  });

  it('opens a path in this app', async () => {
    const { result, openWindow } = await open('/record/r1/preview');
    expect(result).toMatchObject({ opened: 'web', url: '/record/r1/preview' });
    expect(openWindow).toHaveBeenCalledTimes(1);
  });

  it.each(['javascript:alert(1)', '  JAVASCRIPT:alert(1)', 'data:text/html,<b>x</b>', 'vbscript:msgbox(1)', 'file:///etc/passwd'])(
    'opens nothing for %j',
    async (webUrl) => {
      const { result, openWindow, navigateCurrentWindow } = await open(webUrl);
      expect(result).toEqual({ opened: 'none', error: 'Source URL is unavailable.' });
      expect(openWindow).not.toHaveBeenCalled();
      expect(navigateCurrentWindow).not.toHaveBeenCalled();
    },
  );
});
