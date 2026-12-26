import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { en } from '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/ui/auth-guard', () => ({ LoadingScreen: () => <div>loading</div> }));

import GoogleCallbackPage from '../google/callback/page';
import MicrosoftCallbackPage from '../microsoft/callback/page';

const pages: [string, React.ComponentType][] = [
  ['Google', GoogleCallbackPage],
  ['Microsoft', MicrosoftCallbackPage],
];

describe.each(pages)('%s sign-in callback page', (_name, Page) => {
  const show = () =>
    render(
      <Theme>
        <Page />
      </Theme>,
    );

  beforeEach(() => {
    vi.spyOn(window, 'close').mockImplementation(() => undefined);
    window.sessionStorage.clear();
  });
  afterEach(() => {
    cleanup();
    window.opener = null;
    vi.restoreAllMocks();
  });

  it('opened outside the pop-up: says so and links to the sign-in page', () => {
    show();
    expect(screen.getByText(en.auth.login.notCompletedTitle)).toBeTruthy();
    const link = screen.getByRole('link', { name: en.resetPassword.failure.backToSignIn });
    expect(link.getAttribute('href')).toMatch(/^\/login\/?$/);
  });

  it('in the pop-up: answers the window that opened it and closes', () => {
    const postMessage = vi.fn();
    window.opener = { postMessage };
    show();
    expect(postMessage).toHaveBeenCalledTimes(1);
    expect(window.close).toHaveBeenCalled();
    expect(screen.queryByText(en.auth.login.notCompletedTitle)).toBeNull();
  });

  it('refuses an answer to a sign-in this browser did not start', () => {
    const postMessage = vi.fn();
    window.opener = { postMessage };
    window.localStorage.clear();
    window.history.replaceState(null, '', '/?code=c&state=planted#id_token=t&state=planted');
    show();
    expect(postMessage).toHaveBeenCalledTimes(1);
    expect(postMessage.mock.calls[0][0]).toMatchObject({ type: `${_name.toUpperCase()}_AUTH_ERROR` });
    window.history.replaceState(null, '', '/');
  });
});
