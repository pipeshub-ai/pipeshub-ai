'use client';

import { useState, useCallback, useEffect, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { takeSignInRefusal, useAuthStore } from '@/config';
import { toast } from '@/lib/store/toast-store';
import { i18n } from '@/lib/i18n';
import { fetchAndSetCurrentUser } from '@/lib/auth/hydrate-user';
import { AuthApi, type SignInResponse } from '../api';
import { peekReturnTo } from '@/lib/auth/post-sign-in-return';
import { getApiBaseUrl } from '@/lib/utils/api-base-url';
import { desktopOAuthErrorMessage, isElectron, runDesktopOAuth } from '@/lib/electron';
import { createPkcePair, makeDesktopState } from '@/lib/auth/desktop-oauth';
import { getSamlErrorDescription } from '../../../ee/lib/auth/saml-errors';
import { SAML_WEB_VERIFIER_KEY } from '../../../ee/lib/auth/saml-web-signin';
import {
  formatBlockedUntil,
  getUserAccountApiErrorMessage,
  getUserAccountApiResponseMessage,
  getUserAccountBlockedUntil,
} from '@/lib/api/user-account-api-error';
import { getUserFacingErrorMessage, isProcessedError } from '@/lib/api/api-error';
import { apiErrorStatus } from '@/lib/api/caught-api-error';

const EMAIL_OFF_REASONS = new Set(['smtp_not_configured', 'email_turned_off']);

/** The server cannot send email at all, so no link or code will come: only an admin can change that. */
function emailIsOff(err: unknown): boolean {
  const body = (err as { response?: { data?: { error?: { reasonCode?: unknown } } } } | null)?.response?.data;
  const code = isProcessedError(err) ? err.reasonCode : body?.error?.reasonCode;
  return typeof code === 'string' && EMAIL_OFF_REASONS.has(code);
}

function toastEmailOff(): void {
  toast.error(i18n.t('setupRequired.emailOff.title'), {
    description: i18n.t('setupRequired.emailOff.body'),
    showCloseButton: true,
  });
}

// ─── Local error classification (login-module only) ───────────────────────────

type AuthErrorKind = 'wrongPassword' | 'accessRevoked' | 'noPasswordSet' | 'generic';

/** The server's own words, lower-cased, for the English fallback checks below. */
function serverText(error: unknown): string {
  const fromBody = getUserAccountApiResponseMessage(error);
  if (fromBody) return fromBody.toLowerCase();
  return isProcessedError(error) ? error.message.toLowerCase() : '';
}

function getBlockedUntilDescription(error: unknown): string | undefined {
  const blockedUntilLocal = formatBlockedUntil(getUserAccountBlockedUntil(error));
  if (!blockedUntilLocal) {
    return undefined;
  }

  return i18n.t('auth.toasts.tryAgainAfter', { time: blockedUntilLocal });
}

/**
 * Structured signals first: the status, and the `[blockedUntil:...]` marker the
 * server puts on every lock. Node sends no reason code for these refusals (its
 * reason stays on the audit line), so the English checks remain as a fallback
 * for answers that carry neither.
 */
function classifyAuthError(error: unknown): AuthErrorKind {
  const status = apiErrorStatus(error) ?? 0;
  if (status === 403 || getUserAccountBlockedUntil(error)) {
    return 'accessRevoked';
  }

  const msg = serverText(error);

  // Account blocked / access revoked / removed
  if (
    msg.includes('blocked') ||
    msg.includes('disabled') ||
    msg.includes('revoked') ||
    msg.includes('suspended') ||
    msg.includes('deleted') ||
    msg.includes('restore your account')
  ) {
    return 'accessRevoked';
  }

  // No password created yet
  if (msg.includes('not created a password') || msg.includes('no password')) {
    return 'noPasswordSet';
  }

  // Wrong password or user-not-found (avoid leaking account existence)
  if (
    msg.includes('incorrect') ||
    msg.includes('invalid password') ||
    msg.includes('wrong password') ||
    status === 404
  ) {
    return 'wrongPassword';
  }

  return 'generic';
}

// ─── Types ────────────────────────────────────────────────────────────────────

export interface AuthError {
  type: 'wrongPassword' | 'accessRevoked' | 'noPasswordSet' | 'generic';
  message?: string;
}

export interface UseAuthActionsOptions {
  /** Current email (used for password sign-in and forgot-password). */
  email: string;
  /** Provider-specific config returned by initAuth. */
  authProviders?: Record<string, Record<string, string>>;
  /** Optional post-auth redirect destination. */
  redirectTo?: string;
  /** This step passed and the policy has another: show the form for `response.allowedMethods`. */
  onNextStep?: (response: SignInResponse, email: string) => void;
}

// ─── Hook ─────────────────────────────────────────────────────────────────────

/**
 * useAuthActions — single source of truth for all sign-in actions.
 *
 * Handles: password sign-in (API → token storage → redirect),
 * forgot-password (API → toast), email OTP, SAML SSO, Google and Microsoft.
 *
 * Every form screen pulls from this hook instead of reimplementing auth logic.
 */
export function useAuthActions({
  email,
  authProviders: _authProviders = {},
  redirectTo,
  onNextStep,
}: UseAuthActionsOptions) {
  const router = useRouter();
  const setTokens = useAuthStore((s) => s.setTokens);
  const setUser = useAuthStore((s) => s.setUser);
  const logout = useAuthStore((s) => s.logout);

  const [loading, setLoading] = useState(false);
  const [forgotLoading, setForgotLoading] = useState(false);
  const [googleLoading, setGoogleLoading] = useState(false);
  const [ssoLoading, setSsoLoading] = useState(false);
  const [microsoftLoading, setMicrosoftLoading] = useState(false);
  const [otpSendLoading, setOtpSendLoading] = useState(false);
  const [otpVerifyLoading, setOtpVerifyLoading] = useState(false);
  const [error, setError] = useState<AuthError | null>(null);
  /** Prevents overlapping Microsoft backend auth if onSuccess fired more than once. */
  const microsoftSignInInFlightRef = useRef(false);

  // An address returnTo wins; else what the tab remembered (a session that expired on the page that asked).
  // GuestGuard reads the same as the store flips to signed in, so this leaves it in place.
  const afterSignIn = useCallback(
    (): string => redirectTo || peekReturnTo() || '/chat',
    [redirectTo],
  );
  const clearError = useCallback(() => setError(null), []);
  const checkUserSession = useCallback(async (): Promise<boolean> => {
    return fetchAndSetCurrentUser();
  }, []);

  /** True when the answer asks for another sign-in step, which the page then shows. */
  const continueToNextStep = useCallback(
    (response: SignInResponse): boolean => {
      if (response.nextStep === undefined || !response.allowedMethods?.length) return false;
      toast.info(i18n.t('auth.toasts.additionalVerification'), {
        description: response.message ?? i18n.t('auth.toasts.completeNextStep'),
      });
      onNextStep?.(response, email.trim());
      return true;
    },
    [email, onNextStep],
  );

  // ── Password sign-in ────────────────────────────────────────────────────────

  const signInWithPassword = useCallback(
    async (password: string) => {
      if (loading || !password) return;
      setLoading(true);
      setError(null);

      try {
        const response = await AuthApi.signInWithPassword(email, password);

        if (response.accessToken) {
          setTokens(response.accessToken, response.refreshToken);
          if (response.user) {
            setUser(response.user);
          }
          // Store email for returning-user auto-login
          if (typeof window !== 'undefined') {
            localStorage.setItem('pipeshub_last_email', email);
          }
          router.push(afterSignIn());
        } else if (!continueToNextStep(response)) {
          setError({
            type: 'generic',
            message: response.message ?? i18n.t('auth.toasts.unexpectedResponse'),
          });
        }
      } catch (err: unknown) {
        const kind = classifyAuthError(err);
        if (takeSignInRefusal(err)) return;
        const bodyMsg = getUserAccountApiResponseMessage(err);
        const apiMsg = getUserAccountApiErrorMessage(
          err,
          i18n.t('auth.toasts.signInFailed'),
        );

        if (kind === 'accessRevoked') {
          const blockedUntilDescription = getBlockedUntilDescription(err);
          if (bodyMsg) {
            toast.error(bodyMsg, {
              description: blockedUntilDescription,
              duration: null,
              showCloseButton: true,
            });
          } else {
            toast.error(i18n.t('auth.common.accountDisabled'), {
              description:
                blockedUntilDescription ??
                i18n.t('auth.common.tooManyIncorrectCredentials'),
              duration: null,
              showCloseButton: true,
            });
          }
        } else if (kind === 'noPasswordSet') {
          toast.info(i18n.t('auth.toasts.noPasswordSetTitle'), {
            description: i18n.t('auth.toasts.noPasswordSetDescription'),
          });
        } else {
          toast.error(apiMsg, { showCloseButton: true });
        }

        setError({
          type: kind,
          message:
            kind === 'generic' || kind === 'wrongPassword' ? apiMsg : undefined,
        });
      } finally {
        setLoading(false);
      }
    },
    [email, loading, afterSignIn, router, setTokens, setUser, continueToNextStep],
  );

  // ── Forgot password ─────────────────────────────────────────────────────────

  const forgotPassword = useCallback(async () => {
    if (forgotLoading) return;
    setForgotLoading(true);
    try {
      await AuthApi.forgotPassword(email);
      toast.success(i18n.t('auth.toasts.checkInbox'), {
        description: i18n.t('auth.toasts.resetLinkSent'),
      });
    } catch (err: unknown) {
      if (emailIsOff(err)) {
        toastEmailOff();
        return;
      }
      toast.error(i18n.t('auth.toasts.resetRequestFailed'), {
        description: getUserFacingErrorMessage(err, i18n.t('auth.toasts.tryAgainLater')),
      });
    } finally {
      setForgotLoading(false);
    }
  }, [email, forgotLoading]);

  // ── SAML SSO ────────────────────────────────────────────────────────────────

  // The desktop SAML sign-in this form started: unmounting cancels it, and a result that comes back late is dropped.
  const samlDesktopFlowRef = useRef<{ cancel: () => void } | null>(null);
  useEffect(
    () => () => {
      samlDesktopFlowRef.current?.cancel();
      samlDesktopFlowRef.current = null;
    },
    [],
  );

  /**
   * SAML SSO redirect through /api/v1/saml/signIn, with the auth session token
   * so the server knows the organisation. The browser proves the sign-in with a
   * PKCE verifier on the success page; the desktop app with a deep link.
   */
  const redirectToSSO = useCallback(() => {
    const sessionToken =
      typeof window !== 'undefined'
        ? sessionStorage.getItem('auth_session_token')
        : null;
    const params = new URLSearchParams({ email });
    if (sessionToken) params.set('sessionToken', sessionToken);
    const samlSignInHref = () => {
      const dest = new URL(
        '/api/v1/saml/signIn',
        getApiBaseUrl() || window.location.origin,
      );
      params.forEach((value, key) => {
        dest.searchParams.set(key, value);
      });
      return dest.href;
    };

    if (!isElectron()) {
      void (async () => {
        try {
          const { verifier, challenge } = await createPkcePair();
          sessionStorage.setItem(SAML_WEB_VERIFIER_KEY, verifier);
          params.set('client', 'web');
          params.set('code_challenge', challenge);
          window.location.assign(samlSignInHref());
        } catch {
          // eslint-disable-next-line api-errors/no-toast-without-error -- making the PKCE pair failed in the browser, not an API call
          toast.error(i18n.t('auth.login.samlSignInFailedTitle'), {
            description: i18n.t('auth.login.samlSignInFailedDescription'),
          });
        }
      })();
      return;
    }

    if (ssoLoading) return;
    setSsoLoading(true);
    setError(null);
    // Marked before the first await, so a form that goes while the PKCE pair is made starts nothing.
    const attempt = { cancel: () => {} };
    samlDesktopFlowRef.current = attempt;
    void (async () => {
      try {
        const { verifier, challenge } = await createPkcePair();
        if (samlDesktopFlowRef.current !== attempt) return;
        const random = Array.from(window.crypto.getRandomValues(new Uint8Array(16)))
          .map((b) => b.toString(16).padStart(2, '0'))
          .join('');
        const state = makeDesktopState(random);
        params.set('client', 'desktop');
        params.set('state', state);
        params.set('code_challenge', challenge);

        const flow = runDesktopOAuth({
          provider: 'saml',
          authUrl: samlSignInHref(),
          expectedState: state,
        });
        attempt.cancel = flow.cancel;
        const result = await flow.promise;

        if (result.saml_error) {
          toast.error(i18n.t('auth.login.samlErrorTitle'), {
            description: getSamlErrorDescription(result.saml_error),
          });
          return;
        }
        if (!result.code) throw new Error('No sign-in code was returned.');

        const response = await AuthApi.exchangeSamlDesktopCode(result.code, verifier);
        // Cancelling cannot stop an exchange already under way: the form may have gone meanwhile.
        if (samlDesktopFlowRef.current !== attempt) return;
        samlDesktopFlowRef.current = null;
        if (!response.accessToken || !response.refreshToken) {
          throw new Error('SSO sign-in did not return a session.');
        }
        // Read first: the page it opens as the store flips forgets it, while this still waits for the account.
        const destination = afterSignIn();
        setTokens(response.accessToken, response.refreshToken);
        if (!(await fetchAndSetCurrentUser())) {
          logout();
          throw new Error('Could not load your account after SSO sign-in.');
        }
        localStorage.setItem('pipeshub_last_email', email);
        router.push(destination);
      } catch (err: unknown) {
        const message = desktopOAuthErrorMessage(err, 'SSO');
        if (message) {
          toast.error(i18n.t('auth.login.samlSignInFailedTitle'), { description: message });
        }
      } finally {
        setSsoLoading(false);
      }
    })();
  }, [email, ssoLoading, afterSignIn, router, setTokens, logout]);

  // ── Google / Microsoft ──────────────────────────────────────────────────────

  /**
   * Google sign-in via custom popup flow.
   * Receives the id_token credential from GoogleSignInButton and
   * authenticates it against the backend.
   */
  const signInWithGoogle = useCallback(
    async (credential: string) => {
      if (googleLoading) return;
      setGoogleLoading(true);
      setError(null);
      try {
        const response = await AuthApi.signInWithGoogle(credential);
        if (response.accessToken) {
          setTokens(response.accessToken, response.refreshToken);
          if (response.user) setUser(response.user);
          if (typeof window !== 'undefined') {
            localStorage.setItem('pipeshub_last_email', email);
          }
          router.push(afterSignIn());
        } else if (!continueToNextStep(response)) {
          setError({
            type: 'generic',
            message: response.message ?? i18n.t('auth.toasts.googleSignInFailed'),
          });
        }
      } catch (err: unknown) {
        const kind = classifyAuthError(err);
        if (takeSignInRefusal(err)) return;
        const bodyMsg = getUserAccountApiResponseMessage(err);
        const apiMsg = getUserAccountApiErrorMessage(
          err,
          i18n.t('auth.toasts.googleSignInFailed'),
        );
        if (kind === 'accessRevoked') {
          const blockedUntilDescription = getBlockedUntilDescription(err);
          if (bodyMsg) {
            toast.error(bodyMsg, {
              description: blockedUntilDescription,
              duration: null,
              showCloseButton: true,
            });
          } else {
            toast.error(i18n.t('auth.common.accountDisabled'), {
              description: blockedUntilDescription ?? i18n.t('auth.toasts.contactAdmin'),
              duration: null,
              showCloseButton: true,
            });
          }
        } else {
          toast.error(apiMsg, { showCloseButton: true });
        }
        setError({ type: kind, message: kind === 'generic' ? apiMsg : undefined });
      } finally {
        setGoogleLoading(false);
      }
    },
    [email, googleLoading, afterSignIn, router, setTokens, setUser, continueToNextStep],
  );

  const sendLoginOtp = useCallback(async (): Promise<boolean> => {
    if (otpSendLoading) return false;
    setOtpSendLoading(true);
    setError(null);
    try {
      await AuthApi.generateLoginOtp(email.trim());
      toast.success(i18n.t('auth.toasts.checkEmail'), {
        description: i18n.t('auth.toasts.otpSentDescription'),
      });
      return true;
    } catch (err: unknown) {
      if (emailIsOff(err)) {
        toastEmailOff();
        return false;
      }
      toast.error(i18n.t('auth.toasts.otpSendFailed'), {
        description: getUserFacingErrorMessage(err, i18n.t('auth.toasts.tryAgainLater')),
      });
      return false;
    } finally {
      setOtpSendLoading(false);
    }
  }, [email, otpSendLoading]);

  const signInWithOtp = useCallback(
    async (otp: string) => {
      if (otpVerifyLoading || !otp) return;
      setOtpVerifyLoading(true);
      setError(null);
      try {
        const response = await AuthApi.signInWithOtp(email.trim(), otp);

        if (response.accessToken) {
          setTokens(response.accessToken, response.refreshToken);
          if (response.user) {
            setUser(response.user);
          }
          if (typeof window !== 'undefined') {
            localStorage.setItem('pipeshub_last_email', email.trim());
          }
          router.push(afterSignIn());
          return;
        }

        if (continueToNextStep(response)) return;

        const unexpectedMsg =
          response.message ?? i18n.t('auth.toasts.unexpectedResponse');
        toast.error(i18n.t('auth.toasts.signInFailedTitle'), {
          description: unexpectedMsg,
        });
        setError({
          type: 'generic',
          message: unexpectedMsg,
        });
      } catch (err: unknown) {
        const kind = classifyAuthError(err);
        if (takeSignInRefusal(err)) return;
        const bodyMsg = getUserAccountApiResponseMessage(err);
        const apiMsg = getUserAccountApiErrorMessage(
          err,
          i18n.t('auth.toasts.verificationFailed'),
        );

        if (kind === 'accessRevoked') {
          const blockedUntilDescription = getBlockedUntilDescription(err);
          if (bodyMsg) {
            toast.error(bodyMsg, {
              description: blockedUntilDescription,
              duration: null,
              showCloseButton: true,
            });
          } else {
            toast.error(i18n.t('auth.common.accountDisabled'), {
              description:
                blockedUntilDescription ??
                i18n.t('auth.common.tooManyIncorrectCredentials'),
              duration: null,
              showCloseButton: true,
            });
          }
        } else {
          toast.error(apiMsg, { showCloseButton: true });
        }

        setError({
          type: 'generic',
          message: apiMsg,
        });
      } finally {
        setOtpVerifyLoading(false);
      }
    },
    [email, otpVerifyLoading, afterSignIn, router, setTokens, setUser, continueToNextStep],
  );

  const signInWithMicrosoft = useCallback(
    async (credentials: { accessToken: string; idToken: string }) => {
      if (microsoftLoading || microsoftSignInInFlightRef.current) return;
      microsoftSignInInFlightRef.current = true;
      setMicrosoftLoading(true);
      setError(null);
      try {
        const response = await AuthApi.signInWithMicrosoft(credentials);
        if (response.accessToken) {
          setTokens(response.accessToken, response.refreshToken);
          if (response.user) setUser(response.user);
          if (typeof window !== 'undefined') {
            localStorage.setItem('pipeshub_last_email', email);
          }
          router.push(afterSignIn());
        } else if (!continueToNextStep(response)) {
          setError({
            type: 'generic',
            message: response.message ?? i18n.t('auth.toasts.microsoftSignInFailed'),
          });
        }
      } catch (err: unknown) {
        const kind = classifyAuthError(err);
        if (takeSignInRefusal(err)) return;
        const bodyMsg = getUserAccountApiResponseMessage(err);
        const apiMsg = getUserAccountApiErrorMessage(
          err,
          i18n.t('auth.toasts.microsoftSignInFailed'),
        );
        if (kind === 'accessRevoked') {
          const blockedUntilDescription = getBlockedUntilDescription(err);
          if (bodyMsg) {
            toast.error(bodyMsg, {
              description: blockedUntilDescription,
              duration: null,
              showCloseButton: true,
            });
          } else {
            toast.error(i18n.t('auth.common.accountDisabled'), {
              description: blockedUntilDescription ?? i18n.t('auth.toasts.contactAdmin'),
              duration: null,
              showCloseButton: true,
            });
          }
        } else {
          toast.error(apiMsg, { showCloseButton: true });
        }
        setError({ type: kind, message: kind === 'generic' ? apiMsg : undefined });
      } finally {
        microsoftSignInInFlightRef.current = false;
        setMicrosoftLoading(false);
      }
    },
    [email, microsoftLoading, afterSignIn, router, setTokens, setUser, continueToNextStep],
  );

  return {
    signInWithPassword,
    forgotPassword,
    redirectToSSO,
    signInWithGoogle,
    signInWithMicrosoft,
    sendLoginOtp,
    signInWithOtp,
    checkUserSession,
    clearError,
    loading,
    forgotLoading,
    googleLoading,
    ssoLoading,
    microsoftLoading,
    otpSendLoading,
    otpVerifyLoading,
    error,
  };
}
