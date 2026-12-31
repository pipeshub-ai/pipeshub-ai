'use client';

import { Suspense, useEffect, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import NotFound from '@/app/(main)/not-found';
import { selectDashboardsEnabled, selectFeatureFlagsLoaded, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { DashboardsApi } from './api';
import { DashboardsList, DashboardView, Unavailable } from './components';
import type { DashboardCapabilities } from './types';

/** A server that does not say in this time whether it can count is taken at its silence: the page tries, and says what it meets. */
const ASK_WAIT_MS = 2_000;

/** `/dashboards/` lists a person's dashboards, `?dashboardId=` opens one. The address holds that id and nothing else. */
function Dashboards() {
  const id = useSearchParams().get('dashboardId');
  const [served, setServed] = useState<DashboardCapabilities | null>(null);

  useEffect(() => {
    const aborter = new AbortController();
    DashboardsApi.capabilities(aborter.signal).then(setServed, (error: { statusCode?: number } | undefined) => {
      // Only "no such route" says that the server has none. After another failure the page tries, and says what it meets.
      if (!aborter.signal.aborted) setServed({ available: error?.statusCode !== 404, reasons: [] });
    });
    const waited = setTimeout(() => setServed((said) => said ?? { available: true, reasons: [] }), ASK_WAIT_MS);
    return () => {
      aborter.abort();
      clearTimeout(waited);
    };
  }, []);

  if (!served) return null;
  if (!served.available) return <Unavailable reasons={served.reasons ?? []} />;
  return id ? <DashboardView key={id} id={id} /> : <DashboardsList />;
}

export default function DashboardsPage() {
  const loaded = useFeatureFlagsStore(selectFeatureFlagsLoaded);
  const enabled = useFeatureFlagsStore(selectDashboardsEnabled);
  if (!loaded) return null;
  // Off, or not known to be on: the address is one that does not exist.
  if (!enabled) return <NotFound />;
  // No ServiceGate: it would take titles and values away while the query service is down, and let every open page ask again at
  // the moment it returns. Each tile says by itself that it could not be read.
  return (
    <Suspense>
      <Dashboards />
    </Suspense>
  );
}
