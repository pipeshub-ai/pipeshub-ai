'use client';

import React from 'react';
import { Badge as RadixBadge } from '@radix-ui/themes';
import { MaterialIcon } from './MaterialIcon';
import { TONES, type Tone } from './design-config';

type RadixBadgeProps = React.ComponentPropsWithoutRef<typeof RadixBadge>;

export interface BadgeProps extends Omit<RadixBadgeProps, 'variant' | 'color' | 'size' | 'highContrast' | 'radius'> {
  /** What the badge says (design-config.ts). Default: `neutral`. */
  tone?: Tone;
  /** `md` only beside a page title or a 14px heading. Default: `sm`. */
  size?: 'sm' | 'md';
  /** A Material icon before the word. */
  icon?: string;
  /** A dot before the word, for a live state such as connected or syncing. */
  dot?: boolean;
}

/** The one badge: a soft pill with a word in it. */
export const Badge = React.forwardRef<HTMLSpanElement, BadgeProps>(function Badge(
  { tone = 'neutral', size = 'sm', icon, dot, children, ...rest },
  ref,
) {
  return (
    <RadixBadge ref={ref} {...rest} variant="soft" color={TONES[tone].color} size={size === 'md' ? '2' : '1'} data-tone={tone}>
      {dot && <span className="badge-dot" aria-hidden="true" />}
      {icon && <MaterialIcon name={icon} size={size === 'md' ? 14 : 12} />}
      {children}
    </RadixBadge>
  );
});
