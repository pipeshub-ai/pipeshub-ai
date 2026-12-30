'use client';

import { ErrorFallback } from '@/app/components/ui/error-boundary';
import { useGroupsStore } from './store';

/** The rows stay in the store after a crash: Try again drops them first, or it draws the same bad rows and crashes again. */
export default function Error({ error, reset }: { error: Error; reset: () => void }) {
  return (
    <ErrorFallback
      nested
      error={error}
      reset={() => {
        useGroupsStore.getState().reset();
        reset();
      }}
    />
  );
}
