/** A failure in a root layout gets the app's own error page, not Next's unbranded one. */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';

import testI18n, { en } from '@/lib/__tests__/test-i18n';

// Marked, so a test can tell an in-app navigation from a plain link that loads the page.
vi.mock('next/link', () => ({
  default: ({ href, children }: { href: string; children: React.ReactNode }) => (
    <a href={href} data-next-link="">
      {children}
    </a>
  ),
}));
vi.mock('@/lib/i18n/config', () => ({ default: testI18n }));
vi.mock('@/app/components/ui/icon-font-script', () => ({ IconFontScript: () => null }));

import GlobalError from '../global-error';
import { ErrorFallback } from '@/app/components/ui/error-boundary';

/** The page brings its own <html>; render what its <body> holds, as the browser would show it. */
function renderBody(error: Error & { digest?: string }, reset: () => void) {
  const page = GlobalError({ error, reset }) as React.ReactElement<{ children: React.ReactNode }>;
  expect(page.type).toBe('html');
  const body = React.Children.toArray(page.props.children).find(
    (child): child is React.ReactElement<{ children: React.ReactNode }> =>
      React.isValidElement(child) && child.type === 'body',
  );
  expect(body).toBeTruthy();
  return render(<>{body!.props.children}</>);
}

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  // The theme provider reads the system colour scheme; jsdom has no matchMedia.
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }));
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('global error page', () => {
  it('shows the same fallback as the error boundary, and Try again resets', () => {
    const reset = vi.fn();
    renderBody(new Error('layout exploded'), reset);

    expect(screen.getByRole('heading', { name: en.common.errorBoundary.title })).toBeTruthy();
    expect(screen.getByRole('link', { name: en.common.errorBoundary.goToChat }).getAttribute('href')).toBe('/chat/');
    // The error's own text is for the console, not the reader.
    expect(screen.queryByText('layout exploded')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: en.common.errorBoundary.retry }));
    expect(reset).toHaveBeenCalledTimes(1);
  });

  it('goes to chat with a full page load, not an in-app navigation that would keep the error', () => {
    renderBody(new Error('layout exploded'), () => undefined);

    const link = screen.getByRole('link', { name: en.common.errorBoundary.goToChat });
    expect(link.getAttribute('href')).toBe('/chat/');
    expect(link.hasAttribute('data-next-link')).toBe(false);
  });

  it('shows the error digest as a reference a report can quote', () => {
    renderBody(Object.assign(new Error('boom'), { digest: '2716345101' }), () => undefined);

    expect(screen.getByText('Reference: 2716345101')).toBeTruthy();
  });
});

describe('error boundary fallback', () => {
  it('shows a reference when the error has a digest', () => {
    render(<ErrorFallback error={Object.assign(new Error('boom'), { digest: 'abc123' })} reset={() => undefined} />);
    expect(screen.getByText('Reference: abc123')).toBeTruthy();
  });

  it('navigates in the app inside a page that still has its layout', () => {
    render(<ErrorFallback error={new Error('boom')} reset={() => undefined} />);
    expect(screen.getByRole('link', { name: en.common.errorBoundary.goToChat }).hasAttribute('data-next-link')).toBe(true);
  });

  it('shows none when it has no digest', () => {
    render(<ErrorFallback error={new Error('boom')} reset={() => undefined} />);
    expect(screen.queryByText(/Reference:/)).toBeNull();
  });
});
