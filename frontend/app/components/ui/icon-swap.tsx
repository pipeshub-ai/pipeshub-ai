import { MaterialIcon } from './MaterialIcon';

interface IconSwapProps {
  from: string;
  to: string;
  swapped: boolean;
  size?: number;
}

/** Two icons trade places: copy to a tick, play to pause. Both stay mounted in one cell, so it can turn round halfway and never moves the layout. */
export function IconSwap({ from, to, swapped, size = 16 }: IconSwapProps) {
  return (
    <span className="icon-swap" data-swapped={swapped} aria-hidden="true">
      <span><MaterialIcon name={from} size={size} /></span>
      <span><MaterialIcon name={to} size={size} /></span>
    </span>
  );
}
