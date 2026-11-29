// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { afterEach, describe, expect, it } from 'vitest';
import { i18n } from '@/lib/i18n';
import de from '@/lib/i18n/locales/de-DE.json';
import { getSamlErrorDescription } from '../saml-errors';

describe('getSamlErrorDescription', () => {
  afterEach(async () => {
    await i18n.changeLanguage('en-US');
  });

  it("describes a changed account in the reader's language", async () => {
    await i18n.changeLanguage('de-DE');

    expect(getSamlErrorDescription('account_changed')).toBe(de.auth.login.samlAccountChangedDescription);
  });

  it('describes the codes the server sends', () => {
    expect(getSamlErrorDescription('saml_sso_disabled')).toBe('SAML SSO is not enabled for your organisation');
    expect(getSamlErrorDescription('sign_in_restart')).toBe(
      'Sign-in could not be completed. Please start again from the login page',
    );
  });

  it('spells out an unknown code', () => {
    expect(getSamlErrorDescription('some_new_code')).toBe('some new code');
  });
});
