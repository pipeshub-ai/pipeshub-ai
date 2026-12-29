'use client';

import React from 'react';
import { Button as RadixButton } from '@radix-ui/themes';
import { MaterialIcon } from './MaterialIcon';
import { Spinner } from './spinner';
import { BUTTON_INTENTS, CONTROL_SIZES, type ButtonIntent, type ControlSize } from './design-config';

type RadixButtonProps = React.ComponentPropsWithoutRef<typeof RadixButton>;

export interface ButtonProps
  extends Omit<RadixButtonProps, 'variant' | 'color' | 'size' | 'highContrast' | 'radius' | 'loading'> {
  /** What the button is for (design-config.ts). Default: `primary`. */
  intent?: ButtonIntent;
  /** A toggle or a picked filter: drawn in the soft accent while on, and announced as pressed. */
  active?: boolean;
  /** Default: `md`. */
  size?: ControlSize;
  /** Works: shows a spinner and takes no press. The width stays the same. */
  loading?: boolean;
  /** Words shown beside the spinner instead of the label, such as "Saving…". The button may change width. */
  loadingLabel?: React.ReactNode;
  /** A Material icon before the label. */
  icon?: string;
  /** A Material icon after the label. */
  iconEnd?: string;
}

/** The one text button. Size, shape, press and hover come from app/design-system.css. */
export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { intent = 'primary', active, size = 'md', loading = false, loadingLabel, icon, iconEnd, disabled, children, asChild, ...rest },
  ref,
) {
  const look = BUTTON_INTENTS[active ? 'accent' : intent];
  const { radix, icon: iconSize, spinner } = CONTROL_SIZES[size];
  const own = { ...look, size: radix, 'data-intent': intent } as const;

  // The one child is the element itself (a link), so nothing can be put around it.
  if (asChild) {
    return (
      <RadixButton ref={ref} aria-pressed={active} {...rest} {...own} asChild disabled={disabled || loading}>
        {children}
      </RadixButton>
    );
  }

  const label = (
    <>
      {icon && <MaterialIcon name={icon} size={iconSize} />}
      {children}
      {iconEnd && <MaterialIcon name={iconEnd} size={iconSize} />}
    </>
  );
  const overlaid = loading && loadingLabel === undefined;

  return (
    <RadixButton
      ref={ref}
      aria-pressed={active}
      {...rest}
      {...own}
      disabled={disabled || loading}
      aria-busy={loading || rest['aria-busy']}
      data-busy={overlaid || undefined}
    >
      {loading && !overlaid ? (
        <span className="button-label">
          <span aria-hidden="true" style={{ display: 'inline-flex' }}>
            <Spinner size={spinner} />
          </span>
          {loadingLabel}
        </span>
      ) : (
        <span className="button-label">{label}</span>
      )}
      {overlaid && (
        <span className="button-mark" aria-hidden="true">
          <Spinner size={spinner} />
        </span>
      )}
    </RadixButton>
  );
});
