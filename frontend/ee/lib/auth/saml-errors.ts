// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

// The shared instance, without loading the app's i18n setup (pages that use this may mock react-i18next).
import i18n from 'i18next';

/** The `saml_error` codes the server sends, each with a short description. */
const SAML_ERROR_DESCRIPTIONS: Record<string, string> = {
  jit_disabled: 'JIT provisioning is disabled for your organisation',
  saml_sso_disabled: 'SAML SSO is not enabled for your organisation',
  auth_failed: 'SAML authentication failed. Please try again',
  sign_in_restart: 'Sign-in could not be completed. Please start again from the login page',
  sign_in_next_step:
    "Your organisation's sign-in has another step after single sign-on, which this page can't continue. Ask your admin to make SAML a one-step sign-in.",
  missing_org_context: 'SAML is not set up for this workspace. Contact your administrator',
  idp_initiated_unavailable:
    "Your organisation signs in from the PipesHub sign-in page, not from your identity provider's app list. Start from the sign-in page.",
  logout_unsupported: "Signing out through your identity provider isn't supported. To sign out, use Sign out in PipesHub",
  response_unsigned:
    "Signing in from your identity provider's app list needs it to sign the whole SAML response. Ask your administrator to turn on response signing, or sign in from the PipesHub sign-in page",
  unknown: 'An unexpected error occurred during sign-in. Please try again',
};

/** A description for a code the server sends; anything else (an address someone made up) reads as an unknown error. */
export function getSamlErrorDescription(code: string): string {
  if (code === 'account_changed') return i18n.t('auth.login.samlAccountChangedDescription');
  return Object.hasOwn(SAML_ERROR_DESCRIPTIONS, code)
    ? SAML_ERROR_DESCRIPTIONS[code]
    : SAML_ERROR_DESCRIPTIONS.unknown;
}
