'use client';

import { ErrorFallback } from '@/app/components/ui/error-boundary';
import { useUsersStore } from './store';

/** The rows stay in the store after a crash: Try again drops them first, or it draws the same bad rows and crashes again. */
export default function Error({ error, reset }: { error: Error; reset: () => void }) {
  return (
    <ErrorFallback
      nested
      error={error}
      reset={() => {
        useUsersStore.getState().reset();
        reset();
      }}
    />
  );
}
