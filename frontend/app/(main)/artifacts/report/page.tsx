'use client';

import { Suspense } from 'react';
import { useSearchParams } from 'next/navigation';
import { ReportView } from './report-view';

function Report() {
  const id = useSearchParams().get('artifactId') ?? '';
  return <ReportView key={id} id={id} />;
}

/** `?artifactId=` opens one report. It does not ask whether dashboards are on: a report that was made stays readable. */
export default function ReportPage() {
  return (
    <Suspense>
      <Report />
    </Suspense>
  );
}
