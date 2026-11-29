// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

// The shared instance, without loading the app's i18n setup (pages that use this may mock react-i18next).
import i18n from 'i18next';

/** Backend SAML error codes → short user-facing descriptions. */
const SAML_ERROR_DESCRIPTIONS: Record<string, string> = {
  jit_Disabled: 'JIT provisioning is disabled for your organisation',
  jit_disabled: 'JIT provisioning is disabled for your organisation',
  Saml_sso_disabled: 'SAML SSO is not enabled for your organisation',
  saml_sso_disabled: 'SAML SSO is not enabled for your organisation',
  auth_failed: 'SAML authentication failed. Please try again',
  sign_in_restart: 'Sign-in could not be completed. Please start again from the login page',
  unknown: 'An unexpected error occurred during sign-in. Please try again',
};

export function getSamlErrorDescription(code: string): string {
  if (code === 'account_changed') return i18n.t('auth.login.samlAccountChangedDescription');
  return SAML_ERROR_DESCRIPTIONS[code] ?? code.replace(/_/g, ' ');
}
