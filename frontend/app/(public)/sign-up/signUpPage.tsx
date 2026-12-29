'use client';

import React, { useState, useEffect } from 'react';
import { useRouter } from 'next/navigation';
import { Flex, Grid, Select, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { useAuthStore, GuestGuard, useSignUpNotice } from '@/config';
import { isValidEmail, validatePassword } from '@/lib/utils/validators';
import { toast } from '@/lib/store/toast-store';
import { LoadingScreen } from '@/app/components/ui/auth-guard';
import { getOrgExists } from '@/lib/api/org-exists-public';
import type { OrgExistsAnswer } from './sign-up-notice';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { apiErrorBody, apiErrorStatus } from '@/lib/api/caught-api-error';
import { fetchAndSetCurrentUser } from '@/lib/auth/hydrate-user';
import { useLanguageStore, type Language } from '@/lib/store/language-store';
import { SUPPORTED_LANGUAGES } from '@/lib/i18n/supported-languages';
import AuthShell from '../components/auth-shell';
import AuthTitleSection from '../components/auth-title-section';
import { AuthField, PasswordField } from '../forms/form-components';
import { SignUpConfirmDialog } from './sign-up-confirm-dialog';
import { AuthApi } from '../api';

const LANGUAGES = Object.values(SUPPORTED_LANGUAGES) as { value: Language; menuName: string }[];

// ─── Component ───────────────────────────────────────────────────────────────

export default function SignUpPage() {
  const router = useRouter();
  const isHydrated = useAuthStore((s) => s.isHydrated);
  const setTokens = useAuthStore((s) => s.setTokens);
  const setUser = useAuthStore((s) => s.setUser);

  const { language, setLanguage } = useLanguageStore();
  const { t } = useTranslation();

  const [orgAllowsSignUp, setOrgAllowsSignUp] = useState(false);

  const [setupToken, setSetupToken] = useState('');
  const [firstName, setFirstName] = useState('');
  const [lastName, setLastName] = useState('');
  const [registeredName, setRegisteredName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');

  const [loading, setLoading] = useState(false);
  const [errors, setErrors] = useState<Record<string, string>>({}); 
  const [showConfirmDialog, setShowConfirmDialog] = useState(false);
  const [orgAnswer, setOrgAnswer] = useState<OrgExistsAnswer>(undefined);
  const notice = useSignUpNotice(orgAnswer, loading);

  useEffect(() => {
    if (!isHydrated) return;
    let cancelled = false;

    void getOrgExists()
      .then((answer) => {
        if (cancelled) return;
        if (answer.exists) {
          router.replace('/login');
          return;
        }
        setOrgAnswer(answer);
        setOrgAllowsSignUp(true);
      })
      .catch(() => {
        if (cancelled) return;
        setOrgAnswer(null);
        setOrgAllowsSignUp(true);
      });

    return () => {
      cancelled = true;
    };
  }, [isHydrated, router]);

  function validate(): boolean {
    const next: Record<string, string> = {};

    if (!setupToken.trim()) next.setupToken = t('auth.signUp.errors.setupTokenRequired');
    if (!firstName.trim()) next.firstName = t('auth.signUp.errors.firstNameRequired');
    if (!lastName.trim()) next.lastName = t('auth.signUp.errors.lastNameRequired');
    if (!registeredName.trim()) next.registeredName = t('auth.signUp.errors.orgNameRequired');

    if (!email.trim()) {
      next.email = t('auth.signUp.errors.emailRequired');
    } else if (!isValidEmail(email.trim())) {
      next.email = t('auth.signUp.errors.emailInvalid');
    }

    if (!password) {
      next.password = t('auth.signUp.errors.passwordRequired');
    } else {
      const pwErr = validatePassword(password);
      if (pwErr) next.password = t(`validation.password.${pwErr}`);
    }

    if (!confirmPassword) {
      next.confirmPassword = t('auth.signUp.errors.confirmPasswordRequired');
    } else if (password !== confirmPassword) {
      next.confirmPassword = t('validation.password.mismatch');
    }

    setErrors(next);
    return Object.keys(next).length === 0;
  }

  function handleFormSubmit(e: React.FormEvent) {
    e.preventDefault();   
    if (!validate()) return;
    setShowConfirmDialog(true);
  }

  async function handleConfirmSignUp() {
    if (loading) return;
    setLoading(true);
    const toastId = toast.loading(t('auth.signUp.savingToast'), {
      description: t('auth.signUp.savingToastDescription'),
    });

    try {
      await AuthApi.signUp({
        email: email.trim(),
        password,
        firstName: firstName.trim(),
        lastName: lastName.trim(),
        registeredName: registeredName.trim(),
        setupToken: setupToken.trim(),
        contactOptOut: notice.contactOptOut,
      });
    } catch (err: unknown) {
      const msg = getUserFacingErrorMessage(err, t('auth.signUp.failToast'));

      toast.dismiss(toastId);
      toast.error(msg);

      const reason = (apiErrorBody(err) as { error?: { reasonCode?: unknown } } | undefined)?.error?.reasonCode;
      if (typeof reason === 'string' && reason.startsWith('setup_token_')) {
        setErrors((prev) => ({ ...prev, setupToken: t('auth.signUp.errors.setupTokenInvalid') }));
      }

      // 409 is the conflict status; the English check is the fallback for a duplicate refused with another one.
      if (
        apiErrorStatus(err) === 409 ||
        msg.toLowerCase().includes('already exists') ||
        msg.toLowerCase().includes('already registered')
      ) {
        setErrors((prev) => ({ ...prev, email: t('auth.signUp.errors.emailAlreadyExists') }));
      }
      setLoading(false);
      return;
    }

    // Creating the org returns no session, so sign in the way the login page does.
    try {
      await AuthApi.initAuth();
      const session = await AuthApi.signInWithPassword(email.trim(), password);
      if (!session.accessToken) {
        throw new Error('Sign-in returned no session');
      }
      setTokens(session.accessToken, session.refreshToken);
      if (session.user) setUser(session.user);
      else void fetchAndSetCurrentUser();
      toast.dismiss(toastId);
      toast.success(t('auth.signUp.successToast'));
      // Setup happens when an action needs it, not in a wizard up front.
      router.push('/');
    } catch {
      // The account exists; only the automatic sign-in failed.
      toast.dismiss(toastId);
      toast.success(t('auth.signUp.accountCreatedToast'), {
        description: t('auth.signUp.accountCreatedDescription'),
      });
      router.replace('/login');
    } finally {
      setLoading(false);
    }
  }

  const isFormFilled =
    setupToken.trim() && firstName.trim() && lastName.trim() && registeredName.trim() && email.trim() && password && confirmPassword;

  return (
    <>
    <GuestGuard>
      {!orgAllowsSignUp ? (
        <LoadingScreen />
      ) : (
      <AuthShell>
        <AuthTitleSection
          title={t('auth.signUp.title')}
          subtitle={t('auth.signUp.subtitle')}
        />

        <form onSubmit={handleFormSubmit}>
          <Flex direction="column" gap="4">
            <AuthField
              id="signup-setup-token"
              label={t('auth.signUp.setupTokenLabel')}
              value={setupToken}
              onChange={(v) => {
                setSetupToken(v);
                setErrors((prev) => ({ ...prev, setupToken: '' }));
              }}
              placeholder={t('auth.signUp.setupTokenPlaceholder')}
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              autoFocus
              required
              disabled={loading}
              error={errors.setupToken}
              hint={t('auth.signUp.setupTokenHint')}
            />

            <Grid columns={{ initial: '1', sm: '2' }} gap="4">
              <AuthField
                id="first-name"
                label={t('auth.signUp.firstNameLabel')}
                value={firstName}
                onChange={(v) => {
                  setFirstName(v);
                  setErrors((prev) => ({ ...prev, firstName: '' }));
                }}
                placeholder={t('auth.signUp.firstNamePlaceholder')}
                autoComplete="given-name"
                required
                disabled={loading}
                error={errors.firstName}
              />

              <AuthField
                id="last-name"
                label={t('auth.signUp.lastNameLabel')}
                value={lastName}
                onChange={(v) => {
                  setLastName(v);
                  setErrors((prev) => ({ ...prev, lastName: '' }));
                }}
                placeholder={t('auth.signUp.lastNamePlaceholder')}
                autoComplete="family-name"
                required
                disabled={loading}
                error={errors.lastName}
              />
            </Grid>

            <AuthField
              id="registered-name"
              label={t('auth.signUp.orgNameLabel')}
              value={registeredName}
              onChange={(v) => {
                setRegisteredName(v);
                setErrors((prev) => ({ ...prev, registeredName: '' }));
              }}
              placeholder={t('auth.signUp.orgNamePlaceholder')}
              autoComplete="organization"
              required
              disabled={loading}
              error={errors.registeredName}
            />

            <AuthField
              id="signup-email"
              label={t('auth.signUp.emailLabel')}
              inputMode="email"
              value={email}
              onChange={(v) => {
                setEmail(v);
                setErrors((prev) => ({ ...prev, email: '' }));
              }}
              placeholder={t('auth.signUp.emailPlaceholder')}
              autoComplete="email"
              required
              disabled={loading}
              error={errors.email}
            />

            <PasswordField
              value={password}
              onChange={(v) => {
                setPassword(v);
                setErrors((prev) => ({ ...prev, password: '' }));
              }}
              label={t('auth.signUp.passwordLabel')}
              placeholder={t('auth.signUp.passwordPlaceholder')}
              error={errors.password}
              hint={t('validation.password.rules')}
              autoComplete="new-password"
              id="signup-password"
              disabled={loading}
            />

            <PasswordField
              value={confirmPassword}
              onChange={(v) => {
                setConfirmPassword(v);
                setErrors((prev) => ({ ...prev, confirmPassword: '' }));
              }}
              label={t('auth.signUp.confirmPasswordLabel')}
              placeholder={t('auth.signUp.confirmPasswordPlaceholder')}
              error={errors.confirmPassword}
              autoComplete="new-password"
              id="signup-confirm-password"
              disabled={loading}
            />

            <Flex direction="column" gap="1">
              <Text as="label" htmlFor="signup-language" size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {t('auth.signUp.preferredLanguageLabel')}
              </Text>
              <Select.Root
                value={language}
                onValueChange={(val) => setLanguage(val as Language)}
                size="3"
                disabled={loading}
              >
                <Select.Trigger id="signup-language" style={{ width: '100%' }} />
                <Select.Content>
                  {LANGUAGES.map((lang) => (
                    <Select.Item key={lang.value} value={lang.value}>
                      {lang.menuName}
                    </Select.Item>
                  ))}
                </Select.Content>
              </Select.Root>
            </Flex>

            {notice.node}

            <Button
              size="lg"
              type="submit"
              disabled={!isFormFilled}
              loading={loading}
              style={{ width: '100%' }}
            >
              {t('auth.signUp.continueButton')}
            </Button>
          </Flex>
        </form>
      </AuthShell>
      )}
    </GuestGuard>

    <SignUpConfirmDialog
      open={showConfirmDialog}
      onOpenChange={setShowConfirmDialog}
      email={email.trim()}
      onConfirm={() => void handleConfirmSignUp()}
    />
    </>
  );
}
