import React from 'react';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/** An icon with a red dot on its corner, on a composer button whose menu or panel narrows what the chat uses. */
export function DotIcon({ name, dot, size, testId }: { name: string; dot: boolean; size?: number; testId?: string }) {
  return (
    <span style={{ position: 'relative', display: 'inline-flex' }}>
      <MaterialIcon name={name} size={size} />
      {dot && (
        <span
          aria-hidden
          data-testid={testId}
          className="pop-in"
          style={{
            position: 'absolute',
            top: -1,
            right: -1,
            width: 7,
            height: 7,
            borderRadius: '50%',
            backgroundColor: 'var(--red-9)',
            boxShadow: '0 0 0 1.5px var(--color-panel-solid)',
            pointerEvents: 'none',
          }}
        />
      )}
    </span>
  );
}
