import type { Badge, Button, Callout } from '@radix-ui/themes';
import type { ComponentProps } from 'react';

/**
 * What the kit components draw for each choice a screen can make. A screen says what a control is for (`intent`,
 * `tone`, `size`), never how it looks, so one line here changes every one of them. Sizes in pixels, radii and
 * motion are the CSS tokens in app/design-system.css.
 */

type RadixButton = ComponentProps<typeof Button>;
type RadixHue = NonNullable<ComponentProps<typeof Badge>['color']>;

/** What a button is for. At most one `primary` per screen, dialog or panel. */
export const BUTTON_INTENTS = {
  /** The one main action: Save, Create, Connect. */
  primary: { variant: 'solid' },
  /** Any other action beside it: Cancel, Edit, Export. */
  secondary: { variant: 'outline', color: 'gray' },
  /** An encouraged action that is not the screen's main one: Add, Try it, Invite in a list. */
  accent: { variant: 'soft' },
  /** Low-key actions in toolbars, rows and headers: More, Clear, Back. */
  quiet: { variant: 'ghost', color: 'gray' },
  /** A text action in the accent, inside a sentence or a row: Show all, Learn more. */
  link: { variant: 'ghost' },
  /** The final confirmation of something that cannot be undone. */
  danger: { variant: 'solid', color: 'red' },
  /** The final confirmation of something that can be undone but has a cost: replace, suspend, leave a session. */
  caution: { variant: 'solid', color: 'amber' },
  /** Opens a delete or remove confirmation. */
  dangerQuiet: { variant: 'soft', color: 'red' },
  /** A remove action in a row or a toolbar, where a filled one would shout. */
  dangerGhost: { variant: 'ghost', color: 'red' },
} as const satisfies Record<string, Pick<RadixButton, 'variant' | 'color'>>;

export type ButtonIntent = keyof typeof BUTTON_INTENTS;

/** sm: rows, toolbars, dense panels. md: the default. lg: sign-in and first-run forms. */
export const CONTROL_SIZES = {
  sm: { radix: '1', icon: 16, spinner: 12 },
  md: { radix: '2', icon: 18, spinner: 14 },
  lg: { radix: '3', icon: 20, spinner: 16 },
} as const;

export type ControlSize = keyof typeof CONTROL_SIZES;

/** What a badge, dot or notice says. The word beside it says the same: colour never stands alone. */
export const TONES = {
  neutral: { color: 'gray', icon: 'info' },
  info: { color: 'blue', icon: 'info' },
  success: { color: 'green', icon: 'check_circle' },
  warning: { color: 'amber', icon: 'warning' },
  danger: { color: 'red', icon: 'error' },
  accent: { color: 'jade', icon: 'auto_awesome' },
} as const satisfies Record<string, { color: RadixHue & ComponentProps<typeof Callout.Root>['color']; icon: string }>;

export type Tone = keyof typeof TONES;

/** Widths of centred dialogs, always capped by the screen. sm: a question. md: a short form. lg: a long form. xl: a picker or preview. */
export const DIALOG_WIDTHS = {
  sm: 'var(--dialog-sm)',
  md: 'var(--dialog-md)',
  lg: 'var(--dialog-lg)',
  xl: 'var(--dialog-xl)',
} as const;

export type DialogWidth = keyof typeof DIALOG_WIDTHS;
