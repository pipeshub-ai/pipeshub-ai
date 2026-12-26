'use client';

import './globals.css';
import { I18nextProvider } from 'react-i18next';
import i18n from '@/lib/i18n/config';
import { ThemeProvider, ThemeScript } from '@/app/components/theme-provider';
import { IconFontScript } from '@/app/components/ui/icon-font-script';
import { ErrorFallback } from '@/app/components/ui/error-boundary';

/**
 * Shown when a root layout itself fails (the group `error.tsx` pages sit inside the layout and
 * cannot catch that). It replaces the whole document, so it brings its own <html> and only the
 * providers the fallback needs: theme and translations, nothing that calls the API.
 */
export default function GlobalError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <html lang={i18n.language || 'en'} suppressHydrationWarning>
      <head>
        <title>PipesHub</title>
        <ThemeScript />
        <IconFontScript />
      </head>
      <body style={{ backgroundColor: 'var(--surface-raised)' }}>
        <I18nextProvider i18n={i18n}>
          <ThemeProvider>
            <ErrorFallback error={error} reset={reset} documentNavigation />
          </ThemeProvider>
        </I18nextProvider>
      </body>
    </html>
  );
}
