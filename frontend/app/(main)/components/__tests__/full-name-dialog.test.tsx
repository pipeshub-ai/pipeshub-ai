import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
const profile = vi.hoisted(() => ({ updateUser: vi.fn() }));
vi.mock('@/app/(main)/workspace/profile/api', () => ({
  ProfileApi: profile,
  getUserIdFromToken: () => 'u1',
  getUserEmailFromToken: () => 'jane@example.com',
}));

import { FullNameDialog } from '../full-name-dialog';

afterEach(() => cleanup());

describe('FullNameDialog', () => {
  it('shrinks below its desktop width instead of forcing a minimum', () => {
    render(
      <Theme>
        <FullNameDialog open onSuccess={vi.fn()} />
      </Theme>,
    );
    const content = screen.getByRole('dialog');
    expect(content.style.minWidth).toBe('');
    // Full width up to its maximum: no width of its own.
    expect(content.style.width).toBe('');
  });
});

describe('FullNameDialog save refused', () => {
  const submit = () => {
    fireEvent.change(screen.getByPlaceholderText('e.g. Jane Smith'), { target: { value: 'Jane Smith' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save and continue' }));
  };

  it("shows the server's reason for the name it refused", async () => {
    profile.updateUser.mockRejectedValue({ type: 'VALIDATION_ERROR', statusCode: 400, message: 'Full name may not contain a URL' });
    render(<Theme><FullNameDialog open onSuccess={vi.fn()} /></Theme>);
    submit();
    expect(await screen.findByText('Full name may not contain a URL')).toBeTruthy();
  });

  it('keeps the generic line for an error that is not the server speaking', async () => {
    profile.updateUser.mockRejectedValue(new TypeError('x is undefined'));
    render(<Theme><FullNameDialog open onSuccess={vi.fn()} /></Theme>);
    submit();
    expect(await screen.findByText('Failed to save your name. Please try again.')).toBeTruthy();
  });
});
