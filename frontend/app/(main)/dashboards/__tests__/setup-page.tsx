import { render } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import DashboardsPage from '../page';

Object.defineProperty(window, 'matchMedia', {
  configurable: true,
  writable: true,
  value: (query: string) => ({ matches: false, media: query, addEventListener: () => {}, removeEventListener: () => {} }),
});

export const switchOn = () => useFeatureFlagsStore.setState({ flags: { ENABLE_DASHBOARDS: true }, readFailed: false });

export const renderPage = () =>
  render(
    <Theme>
      <DashboardsPage />
    </Theme>,
  );
