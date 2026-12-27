import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import {
  isSignInPath,
  keepReturnToFor,
  leaveSignedOutPage,
  peekReturnTo,
  rememberExpiredPage,
  rememberReturnTo,
} from '../post-sign-in-return';

describe('isSignInPath', () => {
  it.each(['/login', '/login/', '/sign-up', '/reset-password', '/reset-email/', '/auth/google/callback'])('%s', (path) => {
    expect(isSignInPath(path)).toBe(true);
  });

  it.each(['/', '/chat/', '/workspace/users', '/oauth/authorize', '/auth/authorize', '/auth/authorize/', '/slack/link'])(
    'not %s, which needs a session',
    (path) => {
      expect(isSignInPath(path)).toBe(false);
    },
  );
});

describe('rememberExpiredPage', () => {
  beforeEach(() => window.sessionStorage.clear());
  afterEach(() => window.history.replaceState(null, '', '/'));

  it('keeps the open page with its query and hash', () => {
    window.history.replaceState(null, '', '/workspace/users?page=2#row-7');
    rememberExpiredPage('u1:o1');
    expect(peekReturnTo()).toBe('/workspace/users?page=2#row-7');
  });

  it('keeps nothing for a sign-in page: the sign-in would come back to itself', () => {
    window.history.replaceState(null, '', '/login/');
    rememberExpiredPage('u1:o1');
    expect(peekReturnTo()).toBeNull();
  });

  it('is for the same account only, also after a guard notes the same page again', () => {
    window.history.replaceState(null, '', '/workspace/users');
    rememberExpiredPage('u1:o1');
    rememberReturnTo('/workspace/users');
    keepReturnToFor('u1:o1');
    expect(peekReturnTo()).toBe('/workspace/users');
    keepReturnToFor('u2:o1');
    expect(peekReturnTo()).toBeNull();
  });
});

describe('leaveSignedOutPage', () => {
  beforeEach(() => window.sessionStorage.clear());
  afterEach(() => {
    keepReturnToFor(null);
    window.history.replaceState(null, '', '/');
  });

  it('forgets the page, and a guard that notes it again changes nothing', () => {
    window.history.replaceState(null, '', '/chat/?conversationId=c1');
    rememberReturnTo('/workspace/users');
    leaveSignedOutPage();
    rememberReturnTo('/chat/?conversationId=c1');
    expect(peekReturnTo()).toBeNull();
  });

  it('does not stop a sign-in page from keeping the address it was given', () => {
    window.history.replaceState(null, '', '/oauth/authorize?client_id=a');
    leaveSignedOutPage();
    window.history.replaceState(null, '', '/login?returnTo=x');
    rememberReturnTo('/oauth/authorize?client_id=a');
    expect(peekReturnTo()).toBe('/oauth/authorize?client_id=a');
  });
});
