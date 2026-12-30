'use client';

import { Suspense, useEffect } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';

import { ServiceGate } from '@/app/components/ui/service-gate';
import {
  useFeatureFlagsStore,
  selectProjectsEnabled,
  selectFeatureFlagsKnown,
  selectFeatureFlagsLoaded,
} from '@/lib/store/feature-flags-store';
import { ProjectList } from './components/project-list';
import { ProjectWorkspaceRedesigned } from './components/project-workspace-redesigned';
import { SettingsPageSkeleton } from '@/app/components/data-display/page-skeletons';

function ProjectsPageContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const rawProjectId = searchParams.get('projectId');
  const projectId = rawProjectId?.trim() ? rawProjectId : null;

  const flagsLoaded = useFeatureFlagsStore(selectFeatureFlagsLoaded);
  // A failed read's stand-in never redirects: only an answer that says it is off (UIADOPT1-FU-1).
  const flagsKnown = useFeatureFlagsStore(selectFeatureFlagsKnown);
  const projectsEnabled = useFeatureFlagsStore(selectProjectsEnabled);

  useEffect(() => {
    if (flagsKnown && !projectsEnabled) {
      router.replace('/chat/');
    }
  }, [flagsKnown, projectsEnabled, router]);

  if (!flagsLoaded || !projectsEnabled) {
    return (
      <SettingsPageSkeleton />
    );
  }

  // Keyed by project so a save still in flight for the previous project lands
  // on an unmounted workspace instead of replacing the new project's state.
  return projectId ? (
    <ProjectWorkspaceRedesigned key={projectId} projectId={projectId} />
  ) : (
    <ProjectList />
  );
}

export default function ProjectsPage() {
  return (
    <ServiceGate services={['query']}>
      <Suspense>
        <ProjectsPageContent />
      </Suspense>
    </ServiceGate>
  );
}
