'use client';

import React from 'react';
import { Button } from '@/app/components/ui/button';

export interface JumpToLatestProps {
  /** "Latest messages", or the count of what arrived while the reader was scrolled up. */
  label: string;
  /** Something new arrived: the pill takes the brand tint, because that is the reason to go back down. */
  fresh?: boolean;
  onJump: () => void;
  'data-testid'?: string;
}

/**
 * The way back to the end of a long chat, shown above the composer once the reader has scrolled up.
 * The caller decides when it shows and where it scrolls; this is only the pill. It is the surface
 * every floating thing over the column uses: a subtle card with an edge, the large radius and the
 * menu shadow. On a touch screen it keeps a 44px target around the 28px pill.
 */
export function JumpToLatest({ label, fresh = false, onJump, 'data-testid': testId }: JumpToLatestProps) {
  return (
    <Button
      intent="secondary"
      size="sm"
      icon="arrow_downward"
      type="button"
      data-testid={testId}
      onClick={onJump}
      className="conversation-fade-in"
      style={{
        pointerEvents: 'auto',
        boxShadow: 'var(--shadow-4)',
        ...(fresh ? { color: 'var(--emerald-11)' } : {}),
      }}
    >
      {label}
    </Button>
  );
}
