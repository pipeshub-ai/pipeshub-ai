'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import type { AuthMethod } from '../api';
import SingleProvider, { type SingleProviderProps } from './single-provider';
import AuthMethodTabs, { type AuthMethodTab } from '../components/auth-method-tabs';
import AuthTitleSection from '../components/auth-title-section';

export interface MultipleProvidersProps extends Pick<SingleProviderProps, 'confirmedEmail' | 'onNextStep'> {
  /** Auth methods returned by initAuth (always 2+). */
  allowedMethods: AuthMethod[];
  /** Provider-specific config (redirect URLs etc.). */
  authProviders: Record<string, Record<string, string>>;
  /** Go back to the email step. */
  onBack?: () => void;
}

function methodTab(method: AuthMethod, t: TFunction): AuthMethodTab<AuthMethod> {
  switch (method) {
    case 'password':
      return { value: method, label: t('auth.login.tabPassword'), icon: '/icons/auth-config/lock-closed.svg' };
    case 'otp':
      return { value: method, label: t('auth.login.tabEmailOtp'), icon: 'mail_lock' };
    case 'samlSso':
      return { value: method, label: 'SSO', icon: 'security' };
    case 'google':
      return { value: method, label: 'Google', icon: '/icons/auth-config/google.svg' };
    case 'microsoft':
      return { value: method, label: 'Microsoft', icon: '/icons/auth-config/windows.svg' };
    default:
      return { value: method, label: method, icon: 'login' };
  }
}

/** Two or more sign-in methods: a tab for each, over the form SingleProvider shows for it. */
export default function MultipleProviders({
  allowedMethods,
  authProviders,
  onBack,
  confirmedEmail,
  onNextStep,
}: MultipleProvidersProps) {
  const { t } = useTranslation();
  const [activeMethod, setActiveMethod] = useState<AuthMethod>(allowedMethods[0]);

  return (
    <>
      <AuthTitleSection />
      <AuthMethodTabs
        tabs={allowedMethods.map((method) => methodTab(method, t))}
        value={activeMethod}
        onChange={setActiveMethod}
      />
      {/* Keyed: another method starts with an empty form. */}
      <div key={activeMethod} className="enter-fade">
        <SingleProvider
          method={activeMethod}
          authProviders={authProviders}
          onBack={onBack}
          hideTitle
          confirmedEmail={confirmedEmail}
          onNextStep={onNextStep}
        />
      </div>
    </>
  );
}
