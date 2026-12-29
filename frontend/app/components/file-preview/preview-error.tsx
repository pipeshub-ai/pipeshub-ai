'use client';

import type React from 'react';
import { Flex } from '@radix-ui/themes';
import { EmptyState } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

interface PreviewErrorProps {
  /** Default: the error mark. */
  icon?: string;
  title: string;
  description?: string;
  /** What is still possible, such as downloading the file. */
  action?: React.ReactNode;
}

/** In place of a document that could not be shown. */
export function PreviewError({ icon = 'error_outline', title, description, action }: PreviewErrorProps) {
  return (
    <Flex role="alert" style={{ height: '100%', width: '100%' }}>
      <EmptyState
        icon={<MaterialIcon name={icon} size={40} color="var(--red-11)" />}
        title={title}
        description={description}
        action={action}
      />
    </Flex>
  );
}
