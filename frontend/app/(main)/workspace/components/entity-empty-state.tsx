'use client';

import React from 'react';
import { Button } from '@/app/components/ui/button';
import { EmptyState } from '@/app/components/ui/empty-state';
import { IconTile } from '@/app/components/ui/icon-tile';

export interface EntityEmptyStateProps {
  /** Material icon name shown at the top */
  icon: string;
  title: string;
  description: string;
  /** CTA button label; the button shows only with `onCtaClick` */
  ctaLabel?: string;
  /** CTA button Material icon name */
  ctaIcon?: string;
  onCtaClick?: () => void;
}

/** The empty state of a whole settings page: `EmptyState` with an icon tile, centred in what is left of the page. */
export function EntityEmptyState({ icon, title, description, ctaLabel, ctaIcon, onCtaClick }: EntityEmptyStateProps) {
  return (
    <EmptyState
      icon={<IconTile icon={icon} size="lg" />}
      title={title}
      titleAs="h2"
      description={description}
      action={
        onCtaClick && (
          <Button intent="accent" icon={ctaIcon} onClick={onCtaClick}>
            {ctaLabel}
          </Button>
        )
      }
      style={{ minHeight: 400 }}
    />
  );
}
