import React from 'react';
import { MaterialIcon } from './MaterialIcon';
import type { Tone } from './design-config';

export interface IconTileProps {
  /** A Material icon, or any mark as children. */
  icon?: string;
  /** Default: `neutral`. */
  tone?: Tone;
  /** The side of the square: sm 24, md 32, lg 40. Default: `md`. */
  size?: 'sm' | 'md' | 'lg';
  children?: React.ReactNode;
  style?: React.CSSProperties;
}

const ICON = { sm: 16, md: 18, lg: 22 } as const;

/** A decorative square behind an icon: a settings row, a notice, a connector without a logo. Never a button. */
export function IconTile({ icon, tone = 'neutral', size = 'md', children, style }: IconTileProps) {
  return (
    <span className="icon-tile" data-size={size} data-tone={tone} aria-hidden="true" style={style}>
      {icon ? <MaterialIcon name={icon} size={ICON[size]} /> : children}
    </span>
  );
}
