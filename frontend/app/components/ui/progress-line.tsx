import React from 'react';

/** A thin bar that fills from its start. Decorative: give the box around it `role="progressbar"` when it is the only thing that says how far. */
export function ProgressLine({ share }: { /** 0 to 1. */ share: number }) {
  return (
    <span
      aria-hidden
      style={{
        display: 'block',
        height: 4,
        borderRadius: 'var(--radius-full)',
        background: 'var(--fill-hover)',
        overflow: 'hidden',
      }}
    >
      <span
        style={{
          display: 'block',
          height: '100%',
          background: 'var(--accent-9)',
          transform: `scaleX(${share})`,
          transformOrigin: 'left',
          transition: 'transform var(--motion-page) var(--motion-ease)',
        }}
      />
    </span>
  );
}
