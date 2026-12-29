import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const user = vi.hoisted(() => ({ isAdmin: false }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean }) => unknown) => selector(user),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
}));

import { LoadFailed } from '../load-failed';

afterEach(cleanup);

describe('LoadFailed', () => {
  it.each([
    [false, /contact your workspace admin/],
    [true, /check the server logs/],
  ])('with isAdmin %s, sends the reader to someone else than themselves', (isAdmin, text) => {
    user.isAdmin = isAdmin;
    render(<Theme><LoadFailed onRetry={() => {}} /></Theme>);
    expect(screen.getByText(text)).toBeTruthy();
    if (isAdmin) expect(screen.queryByText(/workspace admin/)).toBeNull();
  });
});
