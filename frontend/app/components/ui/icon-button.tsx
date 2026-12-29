'use client';

import React from 'react';
import { IconButton as RadixIconButton, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from './MaterialIcon';
import { Spinner } from './spinner';
import { BUTTON_INTENTS, CONTROL_SIZES, type ButtonIntent, type ControlSize } from './design-config';

type RadixIconButtonProps = React.ComponentPropsWithoutRef<typeof RadixIconButton>;

export interface IconButtonProps
  extends Omit<RadixIconButtonProps, 'variant' | 'color' | 'size' | 'highContrast' | 'radius' | 'loading' | 'aria-label'> {
  /** Names the button for a screen reader, as it holds no words. */
  'aria-label': string;
  /** What the button is for (design-config.ts). Default: `quiet`. */
  intent?: ButtonIntent;
  /** A toggle or a picked filter: drawn in the soft accent while on, and announced as pressed. */
  active?: boolean;
  /** The side of the square: sm 28, md 32, lg 40. Default: `sm`. */
  size?: ControlSize;
  /** A Material icon, drawn at the size's own icon size. Use children for any other mark. */
  icon?: string;
  /** Shows a tooltip: `true` repeats the label, a string says something else. */
  tooltip?: boolean | string;
  /** Works: a spinner takes the icon's place and the button takes no press. */
  loading?: boolean;
  /** A round button. */
  round?: boolean;
}

/** The one icon-only button. */
export const IconButton = React.forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton(
  { intent = 'quiet', active, size = 'sm', icon, tooltip, loading = false, round, disabled, children, asChild, ...rest },
  ref,
) {
  const look = BUTTON_INTENTS[active ? 'accent' : intent];
  const { radix, icon: iconSize, spinner } = CONTROL_SIZES[size];
  const mark = icon ? <MaterialIcon name={icon} size={iconSize} /> : children;
  const button = (
    <RadixIconButton
      ref={ref}
      asChild={asChild}
      aria-pressed={active}
      {...rest}
      {...look}
      size={radix}
      radius={round ? 'full' : undefined}
      data-intent={intent}
      disabled={disabled || loading}
      aria-busy={loading || rest['aria-busy']}
    >
      {loading && !asChild ? <Spinner size={spinner} /> : mark}
    </RadixIconButton>
  );
  if (!tooltip) return button;
  return <Tooltip content={tooltip === true ? rest['aria-label'] : tooltip}>{button}</Tooltip>;
});
