import { describe, it, expect } from 'vitest';
import { apiErrorBody, apiErrorCode, apiErrorStatus, oauthErrorMessage, unwrapApiError } from '../caught-api-error';
import {
  getUserAccountApiErrorMessage,
  getUserAccountApiResponseMessage,
  getUserAccountBlockedUntil,
  getUserAccountServerReason,
} from '../user-account-api-error';
import { networkFailure, processedRefusal, serverRefusal } from './public-errors';

const otherOrg = { error: { code: 'HTTP_SLACK_LINK_OTHER_ORG', message: 'This link was sent by another organization.' } };

describe('reading a caught API failure from either client', () => {
  it('finds the AxiosError behind a ProcessedError, and leaves anything else as it is', () => {
    const axiosError = serverRefusal(400, otherOrg);
    const processed = processedRefusal(400, otherOrg);
    expect(unwrapApiError(processed)).toBe(processed.originalError);
    expect(unwrapApiError(axiosError)).toBe(axiosError);
  });

  it('reads the status, code and body from the raw AxiosError and the ProcessedError alike', () => {
    for (const err of [serverRefusal(403, otherOrg), processedRefusal(403, otherOrg)]) {
      expect(apiErrorStatus(err)).toBe(403);
      expect(apiErrorCode(err)).toBe('HTTP_SLACK_LINK_OTHER_ORG');
      expect(apiErrorBody(err)).toEqual(otherOrg);
    }
  });

  it('has no status when no answer came', () => {
    expect(apiErrorStatus(networkFailure())).toBeUndefined();
    expect(apiErrorStatus(new Error('boom'))).toBeUndefined();
  });

  it("prefers an OAuth error_description over the error code, from either client", () => {
    const body = { error: 'invalid_grant', error_description: 'This claim link has expired.' };
    expect(oauthErrorMessage(serverRefusal(400, body), 'fallback')).toBe('This claim link has expired.');
    expect(oauthErrorMessage(processedRefusal(400, body), 'fallback')).toBe('This claim link has expired.');
  });

  it("gives the server's message for a non-OAuth body, and never axios's own text", () => {
    expect(oauthErrorMessage(processedRefusal(404, { error: { message: 'No such request.' } }), 'fallback')).toBe(
      'No such request.',
    );
    expect(oauthErrorMessage(serverRefusal(500), 'fallback')).not.toMatch(/status code/);
  });
});

describe('userAccount error messages', () => {
  it("shows the server's message on a 5xx with a body", () => {
    const err = serverRefusal(502, { error: { code: 'HTTP_BAD_GATEWAY', message: 'Sign-in is briefly unavailable.' } });
    expect(getUserAccountApiErrorMessage(err, 'Sign in failed')).toBe('Sign-in is briefly unavailable.');
  });

  it("never shows axios's text when the server sent no reason", () => {
    expect(getUserAccountApiErrorMessage(serverRefusal(500), 'Sign in failed')).not.toMatch(/status code/);
    expect(getUserAccountApiErrorMessage(networkFailure(), 'Sign in failed')).toBe(
      'Network error. Please check your connection.',
    );
    expect(getUserAccountApiErrorMessage(new AxiosLike(), 'Sign in failed')).toBe('Sign in failed');
  });

  it('gives the caller an empty answer to fill in itself when asked to', () => {
    expect(getUserAccountApiErrorMessage({}, '')).toBe('');
  });

  it('strips the cooldown marker from a flat message body on any status', () => {
    const err = serverRefusal(429, { message: 'Too many attempts. [blockedUntil:2026-12-02T10:00:00.000Z]' });
    expect(getUserAccountApiErrorMessage(err, 'x')).toBe('Too many attempts.');
  });

  it("gives the server's reason only when one came back readable", () => {
    expect(getUserAccountServerReason(serverRefusal(400, { error: { message: 'This link has expired.' } }))).toBe(
      'This link has expired.',
    );
    expect(getUserAccountServerReason(networkFailure())).toBeUndefined();
    expect(getUserAccountServerReason(serverRefusal(502))).toBeUndefined();
    // An id inside a sentence is masked (D4); text that is technical throughout gives nothing.
    expect(
      getUserAccountServerReason(serverRefusal(400, { error: { message: 'Token 0a1b2c3d-1111-2222-3333-444455556666 rejected' } })),
    ).toBe('Token rejected');
    expect(getUserAccountServerReason(serverRefusal(400, { error: { message: "KeyError: 'token'" } }))).toBeUndefined();
  });

  it('strips the cooldown marker and reads its time, from either client', () => {
    const body = { error: { message: 'Your account has been disabled. [blockedUntil:2026-12-02T10:00:00.000Z]' } };
    for (const err of [serverRefusal(400, body), processedRefusal(400, body)]) {
      expect(getUserAccountApiErrorMessage(err, 'x')).toBe('Your account has been disabled.');
      expect(getUserAccountApiResponseMessage(err)).toBe('Your account has been disabled.');
      expect(getUserAccountBlockedUntil(err)).toBe('2026-12-02T10:00:00.000Z');
    }
  });
});

/** A thrown value with only a technical message: never shown. */
class AxiosLike {
  message = 'Request failed with status code 500';
}
