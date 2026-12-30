'use client';

import React, { useLayoutEffect, useRef, useState } from 'react';

/**
 * A section that opens to its own height and closes back, instead of appearing in one frame: rows 0fr to 1fr with a
 * fade (globals.css `.fold`), no bounce. Closed, its content stays drawn (and inert) until the fold has shut, then is
 * removed, as a `{open && ...}` would remove it. Where nothing animates (a test DOM) it is removed at once.
 * Open on its first render, it is simply there (no unfold on page load). It clips its content only while it moves,
 * so focus rings and shadows at its edge show once it has settled.
 */
export function Fold({
  open,
  keepMounted = false,
  children,
  className,
  style,
  ...rest
}: { open: boolean; /** Hide the closed content instead of removing it, for a body whose state must outlive the fold. */ keepMounted?: boolean; children: React.ReactNode } & Omit<React.HTMLAttributes<HTMLDivElement>, 'children'>) {
  const [shown, setShown] = useState(open);
  const [lastOpen, setLastOpen] = useState(open);
  // Open from the start: shown as is, until the first time it closes.
  const [settledOpen, setSettledOpen] = useState(open);
  const [moving, setMoving] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  if (open && !shown) setShown(true);
  if (open !== lastOpen) {
    setLastOpen(open);
    setMoving(true);
    if (!open) setSettledOpen(false);
  }

  useLayoutEffect(() => {
    if (open || !shown) return;
    const el = ref.current;
    // No animation to wait for: gone now, as before.
    if (!el || typeof el.getAnimations !== 'function' || el.getAnimations().length === 0) setShown(false);
  }, [open, shown]);

  if (!shown && !keepMounted) return null;
  return (
    <div
      {...rest}
      ref={ref}
      className={className ? `fold ${className}` : 'fold'}
      data-state={open ? 'open' : 'closed'}
      data-settled={open && settledOpen ? '' : undefined}
      data-moving={moving ? '' : undefined}
      inert={!open}
      style={shown ? style : { ...style, display: 'none' }}
      onAnimationEnd={(e) => {
        if (e.target === e.currentTarget) {
          setMoving(false);
          if (!open) setShown(false);
        }
        rest.onAnimationEnd?.(e);
      }}
    >
      <div>{children}</div>
    </div>
  );
}
