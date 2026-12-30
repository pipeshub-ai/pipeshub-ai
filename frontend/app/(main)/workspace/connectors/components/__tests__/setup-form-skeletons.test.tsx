import React from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { AuthenticateSkeleton } from '../setup-form-skeletons';

afterEach(cleanup);

const separators = (authType: string) => {
  const { container } = render(
    <Theme>
      <AuthenticateSkeleton label="Loading" creating authType={authType} authMethods={1} docLinks={0} />
    </Theme>
  );
  expect(screen.getByRole('status', { name: 'Loading' })).toBeTruthy();
  return container.querySelectorAll('.rt-Separator').length;
};

describe('connector form shimmer', () => {
  it('draws the redirect URL and app sections only when signing in with OAuth', () => {
    expect(separators('OAUTH')).toBe(2);
    cleanup();
    expect(separators('API_TOKEN')).toBe(0);
  });
});
