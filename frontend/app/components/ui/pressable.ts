import type { KeyboardEvent, MouseEvent } from 'react';

type PressEvent = MouseEvent<HTMLElement> | KeyboardEvent<HTMLElement>;

/**
 * Props that make a row or chip that is not a `<button>` work like one: in the tab order, named as a
 * button, pressed with Enter or Space. A new control should be a Radix Button; this is for rows whose
 * layout a button would break. Do not spread it on something that holds another control.
 */
export function pressable(onPress: (event: PressEvent) => void, { disabled = false }: { disabled?: boolean } = {}) {
  return {
    role: 'button' as const,
    tabIndex: disabled ? -1 : 0,
    'aria-disabled': disabled || undefined,
    'data-pressable': '',
    onClick: (event: MouseEvent<HTMLElement>) => {
      if (!disabled) onPress(event);
    },
    onKeyDown: (event: KeyboardEvent<HTMLElement>) => {
      if (event.target !== event.currentTarget || (event.key !== 'Enter' && event.key !== ' ')) return;
      event.preventDefault();
      if (!disabled && !event.repeat) onPress(event);
    },
  };
}
