import { beforeEach, describe, expect, it, vi } from 'vitest';

const post = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api/public-auth-client', () => ({ publicAuthClient: { post } }));

import { ConnectorsApi } from '../api';

const urlOf = (state: string) => `https://api.notion.com/v1/oauth/authorize?state=${encodeURIComponent(state)}`;
const start = (state: string, browserKey: string) => {
  post.mockResolvedValueOnce({ data: { authorizationUrl: urlOf(state), browserKey } });
  return ConnectorsApi.authorizeUserAccessLink('link-token');
};
const finish = async (state: string) => {
  post.mockResolvedValueOnce({ data: { success: true } });
  await ConnectorsApi.completeUserAccessLink('code', state);
  return post.mock.lastCall?.[1];
};

describe('a sign-in started from an emailed connect link', () => {
  beforeEach(() => {
    localStorage.clear();
    post.mockReset();
  });

  it('is finished with the key of the browser that started it, once, also with two of them open', async () => {
    expect(await start('state-a=', 'key-a')).toBe(urlOf('state-a='));
    await start('state-b', 'key-b');
    expect(await finish('state-a=')).toEqual({ code: 'code', state: 'state-a=', browserKey: 'key-a' });
    expect(await finish('state-b')).toEqual({ code: 'code', state: 'state-b', browserKey: 'key-b' });
    expect(await finish('state-b')).toEqual({ code: 'code', state: 'state-b', browserKey: undefined });
  });

  it('has no key in a browser that only received the sign-in URL', async () => {
    expect(await finish('state-a')).toEqual({ code: 'code', state: 'state-a', browserKey: undefined });
  });
});
