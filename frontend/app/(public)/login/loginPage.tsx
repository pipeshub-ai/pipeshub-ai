'use client';

import React, { useState, useEffect, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { Button, Flex, Heading, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useAuthStore, GuestGuard, SignInNotices } from '@/config';
import { toast } from '@/lib/store/toast-store';
import { LoadingScreen } from '@/app/components/ui/auth-guard';
import { useAuthWideLayout } from '@/lib/hooks/use-breakpoint';
import AuthHero from '../components/auth-hero';
import FormPanel from '../components/form-panel';
import { SingleProvider, MultipleProviders } from '../forms';
import { AuthApi, type AuthMethod, type SignInResponse } from '../api';
import { getOrgExists, invalidateOrgExistsCache } from '@/lib/api/org-exists-public';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { getSamlErrorDescription } from '../../../ee/lib/auth/saml-errors';
import { isElectron } from '@/lib/electron';
import { requestElectronServerUrlChange } from '@/lib/store/auth-store';

/** Why an email change failed, by the code `/reset-email` sends. Text in the address itself is never shown. */
const EMAIL_VERIFY_FAILURES = new Map([
  ['missing_token', 'auth.login.emailVerifyMissingToken'],
  ['link_expired', 'auth.login.emailVerifyLinkExpired'],
  ['email_in_use', 'auth.login.emailVerifyEmailInUse'],
]);

// --- Auth step state machine --------------------------------------------------

type AuthStep =
  | { type: 'loading' }
  | {
    type: 'form';
    /** 0 for the first step; a later one follows a step already passed. */
    number: number;
    allowedMethods: AuthMethod[];
    authProviders: Record<string, Record<string, string>>;
    /** The email the earlier steps were passed with. */
    confirmedEmail?: string;
  }
  | { type: 'error'; message: string };

function LoadFailed({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { t } = useTranslation();
  return (
    <Flex direction="column" gap="3" align="center" style={{ textAlign: 'center' }}>
      <Heading size="4">{t('auth.login.loadFailedTitle')}</Heading>
      <Text size="2" color="gray">
        {message}
      </Text>
      <Flex gap="2">
        <Button type="button" size="2" onClick={onRetry}>
          {t('auth.login.retry')}
        </Button>
        {isElectron() && (
          <Button
            type="button"
            size="2"
            variant="soft"
            onClick={() => requestElectronServerUrlChange()}
          >
            {t('electron.serverUrlSetup.changeServer')}
          </Button>
        )}
      </Flex>
    </Flex>
  );
}

export default function LoginPage() {
  const router = useRouter();
  const splitLayout = useAuthWideLayout();
  const isHydrated = useAuthStore((s) => s.isHydrated);
  const { t } = useTranslation();
  const [step, setStep] = useState<AuthStep>({ type: 'loading' });

  // Prevents the initAuth call from running twice in React Strict Mode
  // (where mount effects are intentionally run twice in development).
  const initAuthCalledRef = useRef(-1);
  const [attempt, setAttempt] = useState(0);
  const emailVerifyHandledRef = useRef(false);
  const samlErrorHandledRef = useRef(false);

  // A SAML sign-in that failed comes back here with a code; say why, then clear the address.
  useEffect(() => {
    if (!isHydrated) return;
    if (samlErrorHandledRef.current) return;
    if (typeof window === 'undefined') return;
    const params = new URLSearchParams(window.location.search);

    const samlErrorCode = params.get('saml_error');
    if (samlErrorCode) {
      samlErrorHandledRef.current = true;
      toast.error(t('auth.login.samlErrorTitle'), {
        description: getSamlErrorDescription(samlErrorCode),
      });
      router.replace('/login');
      return;
    }

    if (params.get('error') === 'saml_sso') {
      samlErrorHandledRef.current = true;
      toast.error(t('auth.login.samlSignInFailedTitle'), {
        description: t('auth.login.samlSignInFailedDescription'),
      });
      router.replace('/login');
    }
  }, [isHydrated, router]);

  useEffect(() => {
    if (!isHydrated) return;
    if (emailVerifyHandledRef.current) return;
    if (typeof window === 'undefined') return;
    const params = new URLSearchParams(window.location.search);
    const emailVerify = params.get('email_verify');
    if (emailVerify === 'success' || emailVerify === 'error') {
      emailVerifyHandledRef.current = true;
      if (emailVerify === 'success') {
        toast.success(t('auth.login.emailVerifiedTitle'), {
          description: t('auth.login.emailVerifiedDescription'),
        });
      } else {
        toast.error(t('auth.login.emailVerifyFailedTitle'), {
          description: t(
            EMAIL_VERIFY_FAILURES.get(params.get('email_verify_code') ?? '') ??
              'auth.login.emailVerifyFailedDescription',
          ),
        });
      }
      router.replace('/login');
      return;
    }
  }, [isHydrated, router]);

  useEffect(() => {
    if (!isHydrated) return;
    if (initAuthCalledRef.current === attempt) return;
    initAuthCalledRef.current = attempt;

    void getOrgExists()
      .then(({ exists }) => {
        if (!exists) {
          router.replace('/sign-up');
          return;
        }
        return AuthApi.initAuth();
      })
      .then((response) => {
        if (response === undefined) return;
        setStep({
          type: 'form',
          number: 0,
          allowedMethods: response.allowedMethods ?? [],
          authProviders: response.authProviders ?? {},
        });
      })
      .catch((err: unknown) => {
        // Not a password-only fallback: that hides an unreachable server behind
        // a form that can only fail.
        setStep({
          type: 'error',
          message: getUserFacingErrorMessage(err, t('auth.login.loadFailedDescription')),
        });
      });
  }, [isHydrated, router, attempt, t]);

  const retry = () => {
    invalidateOrgExistsCache();
    setStep({ type: 'loading' });
    setAttempt((n) => n + 1);
  };

  const showNextStep = (response: SignInResponse, email: string) => {
    setStep({
      type: 'form',
      number: response.nextStep,
      allowedMethods: response.allowedMethods,
      authProviders: response.authProviders ?? {},
      confirmedEmail: email,
    });
  };

  function renderForm() {
    switch (step.type) {
      case 'error':
        return <LoadFailed message={step.message} onRetry={retry} />;

      case 'loading':
        // Avoid empty FormPanel (especially with narrow layout / AuthHero hidden === null).
        return <LoadingScreen />;

      case 'form': {
        const shared = {
          authProviders: step.authProviders,
          confirmedEmail: step.confirmedEmail,
          onNextStep: showNextStep,
        };
        return (
          // Keyed: a new step starts with an empty form, never the last step's password or code.
          <React.Fragment key={step.number}>
            {step.allowedMethods.length <= 1 ? (
              <SingleProvider method={step.allowedMethods[0] ?? 'password'} {...shared} />
            ) : (
              <MultipleProviders allowedMethods={step.allowedMethods} {...shared} />
            )}
            {step.number > 0 && (
              <Button type="button" size="2" variant="ghost" onClick={retry} style={{ marginTop: 'var(--space-5)' }}>
                {t('resetPassword.failure.backToSignIn')}
              </Button>
            )}
          </React.Fragment>
        );
      }
    }
  }

  return (
    <GuestGuard>
      <Flex
        direction={splitLayout ? 'row' : 'column'}
        style={{
          minHeight: '100dvh',
          overflow: splitLayout ? 'hidden' : undefined,
        }}
      >
        <AuthHero splitLayout={splitLayout} />
        <FormPanel splitLayout={splitLayout}>
          <Flex direction="column" align="center" style={{ width: '100%' }}>
            <SignInNotices />
            {renderForm()}
          </Flex>
        </FormPanel>
      </Flex>
    </GuestGuard>
  );
}
