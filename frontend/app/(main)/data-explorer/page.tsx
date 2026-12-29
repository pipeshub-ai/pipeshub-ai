'use client';

import { Suspense } from 'react';
import { Flex, Spinner } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { EmptyState } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { selectDataExplorerEnabled, selectFeatureFlagsLoaded, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { DataExplorer } from './components/data-explorer';

/**
 * `/data-explorer`: an org admin's read-only view of the org's raw stored data. Shown only when the server turned it
 * on and the viewer is an admin; the server checks both again on every read, so this is about not showing a dead page.
 */
export default function DataExplorerPage() {
  const { t } = useTranslation();
  const loaded = useFeatureFlagsStore(selectFeatureFlagsLoaded);
  const enabled = useFeatureFlagsStore(selectDataExplorerEnabled);
  const isAdmin = useUserStore(selectIsAdmin);

  if (!loaded || isAdmin === null) {
    return (
      <Flex align="center" justify="center" style={{ height: '100%' }}>
        <Spinner size="3" />
      </Flex>
    );
  }
  if (!enabled || !isAdmin) {
    return (
      <Flex align="center" justify="center" style={{ height: '100%', padding: 'var(--space-5)' }}>
        <EmptyState
          variant="panel"
          icon={<MaterialIcon name="account_tree" size={40} color="var(--text-secondary)" />}
          title={t(enabled ? 'dataExplorer.gate.adminTitle' : 'dataExplorer.gate.offTitle')}
          description={t(enabled ? 'dataExplorer.gate.adminBody' : 'dataExplorer.gate.offBody')}
        />
      </Flex>
    );
  }
  return (
    <Suspense fallback={null}>
      <DataExplorer />
    </Suspense>
  );
}
