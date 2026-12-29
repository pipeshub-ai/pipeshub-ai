import React from 'react';
import { IconSwap } from '@/app/components/ui/icon-swap';

/** The mark at the head of a step in a to-do list: an open circle that turns into a tick when the step is done. */
export function StepTick({ done, style }: { done: boolean; style?: React.CSSProperties }) {
  return (
    <span style={{ display: 'inline-flex', flexShrink: 0, color: done ? 'var(--accent-11)' : 'var(--text-secondary)', ...style }}>
      <IconSwap from="radio_button_unchecked" to="check_circle" swapped={done} size={18} />
    </span>
  );
}
