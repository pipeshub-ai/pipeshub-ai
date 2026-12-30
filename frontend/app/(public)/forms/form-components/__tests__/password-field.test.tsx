import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import en from '@/lib/i18n/locales/en-US.json';
import '@/lib/i18n';
import PasswordField from '../password-field';

afterEach(cleanup);

describe('PasswordField', () => {
  it('offers "Forgot password" as a button that keyboards reach and that submits nothing', () => {
    const onForgotPassword = vi.fn();
    const onSubmit = vi.fn((e: React.FormEvent) => e.preventDefault());
    render(
      <Theme>
        <form onSubmit={onSubmit}>
          <PasswordField value="" onChange={vi.fn()} showForgotPassword onForgotPassword={onForgotPassword} />
        </form>
      </Theme>,
    );
    const button = screen.getByRole('button', { name: en.auth.common.forgotPassword });
    button.focus();
    expect(document.activeElement).toBe(button);
    fireEvent.click(button);
    expect(onForgotPassword).toHaveBeenCalledTimes(1);
    expect(onSubmit).not.toHaveBeenCalled();
  });
});
