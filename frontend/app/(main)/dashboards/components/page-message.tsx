'use client';

import type { ReactNode } from 'react';
import { EmptyState } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/** One message in place of a whole page. */
export function PageMessage({ icon, title, description, action }: { icon: string; title: string; description?: ReactNode; action?: ReactNode }) {
  return (
    <EmptyState icon={<MaterialIcon name={icon} size={40} color="var(--text-secondary)" />} title={title} titleAs="h2" description={description} action={action} />
  );
}
