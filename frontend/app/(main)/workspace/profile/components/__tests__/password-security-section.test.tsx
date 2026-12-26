import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import en from '@/lib/i18n/locales/en-US.json';
import '@/lib/i18n';
import { PasswordSecuritySection } from '../password-security-section';

afterEach(cleanup);

const show = (hasPassword: boolean | null) =>
  render(
    <Theme>
      <PasswordSecuritySection hasPassword={hasPassword} onChangePasswordClick={vi.fn()} onSetPasswordClick={vi.fn()} />
    </Theme>,
  );

describe('PasswordSecuritySection', () => {
  it('speaks of setting a password only when there is none', () => {
    const text = en.workspace.profile.passwordSecurity.setPasswordDescription;
    show(false);
    expect(screen.getByText(text)).toBeTruthy();
    for (const hasPassword of [true, null]) {
      cleanup();
      show(hasPassword);
      expect(screen.queryByText(text)).toBeNull();
      expect(document.body.textContent).not.toMatch(/email/i);
    }
  });
});
