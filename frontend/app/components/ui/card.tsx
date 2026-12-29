'use client';

import React from 'react';
import { Box } from '@radix-ui/themes';
import { pressable } from './pressable';

export interface CardProps extends Omit<React.ComponentPropsWithoutRef<typeof Box>, 'as' | 'asChild' | 'onClick'> {
  /** sm: dense tiles, 12px. md: the default, 16px. lg: a form or a plan, 24px. none: the content draws its own edges. */
  padding?: 'none' | 'sm' | 'md' | 'lg';
  /** `subtle` is the settings ground, one step off the page; `raised` stands on a subtle page. Default: `raised`. */
  surface?: 'raised' | 'subtle';
  /** The chosen one of several cards. */
  selected?: boolean;
  /** Makes the whole card a button: lifts on hover, sinks on press, in the tab order. Not for a card that holds other controls. */
  onPress?: (event: React.MouseEvent<HTMLElement> | React.KeyboardEvent<HTMLElement>) => void;
  /** The same hover and press on a card whose title is the link or button. */
  interactive?: boolean;
  disabled?: boolean;
}

/** The one card: a hairline box. Its look is `.card` in app/design-system.css. */
export const Card = React.forwardRef<HTMLDivElement, CardProps>(function Card(
  { padding = 'md', surface = 'raised', selected, onPress, interactive, disabled, className, ...rest },
  ref,
) {
  const classes = ['card', (onPress || interactive) && !disabled && 'interactive', className].filter(Boolean).join(' ');
  return (
    <Box
      ref={ref}
      {...(onPress ? pressable(onPress, { disabled }) : {})}
      {...rest}
      className={classes}
      data-padding={padding}
      data-surface={surface}
      data-selected={selected || undefined}
    />
  );
});
