'use client';

import { Button } from '@/app/components/ui/button';
import { EmptyState } from '@/app/components/ui/empty-state';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Link } from '@/lib/navigation';

/** An empty, loading or failed state: one plain sentence and, where there is somewhere to go, one way on. */
export function JobsMessage({
  text,
  busy,
  action,
  link,
}: {
  text: string;
  busy?: boolean;
  action?: { label: string; onClick: () => void };
  link?: { label: string; href: string };
}) {
  if (busy) {
    return (
      <ListSkeleton
        variant="two-line"
        count={5}
        glyphSize={16}
        statusLabel={text}
        style={{ flex: 1, padding: 'var(--space-5) var(--space-1)', boxSizing: 'border-box' }}
      />
    );
  }
  return (
    <EmptyState
      title={text}
      action={
        action ? (
          <Button intent="secondary" onClick={action.onClick}>
            {action.label}
          </Button>
        ) : (
          link && (
            <Button intent="secondary" asChild>
              <Link href={link.href}>{link.label}</Link>
            </Button>
          )
        )
      }
    />
  );
}
